#!/usr/bin/env python3
"""PYSEC-004: API keys and token values never leak into text (Python SDK 1.2.2). Expectations: expectations.md.

    python3 check.py --part proof,scripted --out DIR [--tag TEXT]     SDK from $NCA_SDK_SRC (default: this clone's sdk/python/src)
    python3 check.py --part proof,live     --out DIR [--tag TEXT]     needs the live cluster (LIVE_PREFIX, LIVE_SUBNET_PREFIX) and a
                                                                      venv python that holds the SDK (e2e.py insists on it)

Nothing here prints, logs or stores a secret: every value lives in memory only, every report line holds counts, value labels
(``admin.whole``), form names and places (type and attribute names), and passes ``Guard``. Exit 0: every expectation met; 1:
an expectation not met; 3: the proof of the scan failed.
"""

from __future__ import annotations

import argparse
import base64
import collections
import contextlib
import dataclasses
import functools
import gc
import json
import logging
import os
import pickle
import socket
import sys
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
HELPERS = HERE.parent
for _d in (HELPERS / "shared", HELPERS / "PYSEC-006", HELPERS / "PYCMP-005"):
    sys.path.insert(0, str(_d))
import scan  # noqa: E402  (the scanner of PYSEC-006, unchanged)
import endpoint as EP  # noqa: E402
from endpoint import CLUSTER_ID, Endpoint, cut, error, ok, raw, stall, stream, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors
KEYS = EP._load_keys()

# ---------------------------------------------------------------------------------------------------- needles
_orig_forms = scan.forms_of


def _forms_with_hex(value: str) -> dict:
    forms = _orig_forms(value)
    data = value.encode("utf-8")
    forms["hex"] = {data.hex(), data.hex().upper()}
    return forms


scan.forms_of = _forms_with_hex  # Needles.add looks the function up in the module: the hex form joins the other four

NEEDLES = scan.Needles()
GUARD = scan.Guard(NEEDLES)
LABELS: dict[str, str] = {}


def register(label: str, text: str | None) -> None:
    if not text:
        return
    vid = f"V{len(LABELS) + 1:03d}"
    LABELS[vid] = label
    NEEDLES.add(vid, text)


def _b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def register_key(label: str, text: str) -> None:
    prefix, meta, secret = text.split(".")
    data = _b64url_decode(secret)
    for part, value in (("whole", text), ("meta", meta), ("secret", secret), ("secret.hex", data.hex()),
                        ("secret.b64", base64.b64encode(data).decode())):
        register(f"{label}.{part}", value)


def register_join(label: str, value: str, bootstrap: str | None) -> None:
    register(f"{label}.whole", value)
    payload = value[len("ncaj_"):]
    register(f"{label}.payload", payload)
    bearer = json.loads(_b64url_decode(payload))["bearer"]
    register(f"{label}.bearer", bearer)
    secret = bearer[len("nca_tok_"):].partition("_")[2]
    data = _b64url_decode(secret)
    for part, text in (("secret", secret), ("secret.hex", data.hex()), ("secret.b64", base64.b64encode(data).decode())):
        register(f"{label}.{part}", text)
    register(f"{label}.bootstrap", bootstrap)


def register_token(label: str, token) -> None:
    if token.value is None:
        return
    register(f"{label}.whole", token.value)
    register(f"{label}.bootstrap", token.bootstrap)
    try:
        if token.value.startswith("ncaj_"):
            register_join(label + ".parts", token.value, None)
        else:
            register_key(label + ".parts", token.value)
    except Exception as problem:  # noqa: BLE001  (an unexpected shape: the whole value and bootstrap are registered anyway)
        INFO.append(f"{label}: pieces of {token.scope} value not derived ({type(problem).__name__})")


# ---------------------------------------------------------------------------------------------------- output
OUT: Path | None = None
LOG = None
FAILURES: list[str] = []
ROWS: list[tuple] = []        # (case, group, bucket, label, form, place, kind, count)
CASE_ROWS: list[tuple] = []   # (case, wanted class, got class, code, status, echoed, masked, hits)
INFO: list[str] = []


def say(text: str = "") -> None:
    line = GUARD.clean(text)
    print(line, file=sys.__stdout__, flush=True)
    if LOG is not None:
        LOG.write(line + "\n")
        LOG.flush()


def fail(where: str, why: str) -> None:
    FAILURES.append(f"{where}: {why}")
    say(f"FAIL {where}: {why}")


def expect(condition, where: str, why: str) -> bool:
    if not condition:
        fail(where, why)
    return bool(condition)


class TeeOut:
    """sys.stdout during the live part: the raw text is kept for the scan, a guarded copy goes to the log."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self._line = ""

    def write(self, text: str) -> int:
        self.parts.append(text)
        self._line += text
        while "\n" in self._line:
            line, self._line = self._line.split("\n", 1)
            if LOG is not None:
                LOG.write(GUARD.clean(line) + "\n")
                LOG.flush()
        return len(text)

    def flush(self) -> None:
        pass

    def getvalue(self) -> str:
        return "".join(self.parts)


# ---------------------------------------------------------------------------------------------------- state under test
SDK_DIR = Path(nca.__file__).resolve().parent
CLASSIFIER = scan.Classifier(str(SDK_DIR), [str(HERE), str(HELPERS / "shared"), str(HELPERS / "PYSEC-006"), str(HELPERS / "PYCMP-005")])
PRUNE = ("endpoint", "scan", "check", "__main__", "live", "e2e")
CLUSTERS: list = []
RETURNED: list = []
KEPT: list[tuple[str, BaseException]] = []
CAP: scan.Capture | None = None
PACKAGE = "nabedra_container_apps"


def make_cluster(*args, **kwargs):
    cluster = nca.Cluster(*args, **kwargs)
    CLUSTERS.append(cluster)
    return cluster


def is_token(obj) -> bool:
    return type(obj).__name__ == "Token" and type(obj).__module__.startswith(PACKAGE)


def sanitized(obj):
    """What of a returned object is scanned: a Token is the one place where its value and bootstrap may be (the record), so
    only its other fields and its repr, str and format are."""
    if is_token(obj):
        return (obj.id, obj.scope, obj.expires_at, obj.uses_left, obj.workloads, repr(obj), str(obj), format(obj), f"{obj}", "%s" % (obj,))
    if isinstance(obj, (list, tuple)):
        return [sanitized(item) for item in obj]
    return obj


def sdk_objects(roots) -> list:
    """Objects of the SDK's classes reachable through gc.get_referents from ``roots`` (a Token is kept: its repr is Q1)."""
    seen: set[int] = set()
    out = []
    todo = list(roots)
    while todo and len(seen) < 200_000:
        obj = todo.pop()
        if id(obj) in seen or isinstance(obj, (type, type(os), type(print), type(lambda: 0))):
            continue
        seen.add(id(obj))
        module = getattr(type(obj), "__module__", "") or ""
        if module.startswith(PACKAGE):
            out.append(obj)
        if isinstance(obj, (str, bytes, int, float, bool, type(None))):
            continue
        todo.extend(gc.get_referents(obj))
    return out


def sdk_locals_text(exc: BaseException) -> str:
    """What a crash reporter that records locals finds in the SDK's own frames of this exception and its chain (Q8)."""
    lines: list[str] = []
    seen: set[int] = set()
    todo: list = [exc]
    while todo:
        current = todo.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        tb = current.__traceback__
        while tb is not None:
            frame = tb.tb_frame
            if CLASSIFIER.of(frame.f_code.co_filename) == "sdk-frame":
                for name, value in list(frame.f_locals.items()):
                    try:
                        lines.append(f"{frame.f_code.co_name}.{name} = {value!r}")
                    except Exception:  # noqa: BLE001
                        pass
            tb = tb.tb_next
        todo += [current.__cause__, current.__context__]
    return "\n".join(lines)


def texts_of(exc: BaseException, *, locals_text: bool = False) -> list[tuple[str, object]]:
    out = list(scan.exception_texts(exc))
    try:
        out.append(("format_exception", "".join(traceback.format_exception(exc))))
        out.append(("format_exception_only", "".join(traceback.format_exception_only(exc))))
        out.append(("TracebackException", "\n".join(traceback.TracebackException.from_exception(exc).format())))
        if locals_text:
            out.append(("capture_locals", sdk_locals_text(exc)))
    except Exception as problem:  # noqa: BLE001
        fail("harness", f"formatting {type(exc).__name__} raised {type(problem).__name__}")
    return out


def record(case: str, group: str, walk: scan.Walk, *, only: str | None = None, skip: str | None = None) -> int:
    total = 0
    for hit in walk.hits:
        if (only is not None and hit.bucket != only) or hit.bucket == skip:
            continue
        ROWS.append((case, group, hit.bucket, LABELS.get(hit.vid, hit.vid), hit.form, hit.place[-110:], hit.kind, hit.count))
        if hit.bucket != "caller-frame":
            total += hit.count
    return total


def scan_texts(case: str, group: str, items) -> int:
    walk = scan.Walk(NEEDLES, CLASSIFIER, prune_modules=PRUNE)
    walk.run([(name, obj) for name, obj in items])
    return record(case, group, walk)


def checkpoint(case: str, exc: BaseException | None = None, cluster=None) -> int:
    """After one case: the exception, its texts, its Cluster, and what the capture saw so far."""
    hits = 0
    if exc is not None:
        hits += scan_texts(case, "exception.text", texts_of(exc))
        walk = scan.Walk(NEEDLES, CLASSIFIER, prune_modules=PRUNE).run([(case, exc)])
        hits += record(case, "exception.object", walk, only="object")
        record(case, "exception.frames (Q8, not counted)", walk, skip="object")
    if cluster is not None:
        hits += record(case, "cluster", scan.Walk(NEEDLES, CLASSIFIER, prune_modules=PRUNE).run([(case, cluster)]))
    if CAP is not None:
        hits += scan_texts(case, "capture", list(CAP.texts()))
    return hits


def final_scan(label: str, *, threads: bool = True) -> dict:
    """The gc.get_referents search of Q7 over everything alive, once, at the end of a part."""
    gc.collect()
    result: dict = {}
    clusters = [obj for obj in gc.get_objects() if type(obj) is nca.Cluster]
    clusters += [c for c in CLUSTERS if not any(c is d for d in clusters)]
    result["clusters"] = len(clusters)
    result["cluster"] = record(label, "cluster", scan.Walk(NEEDLES, CLASSIFIER, prune_modules=PRUNE).run([(f"Cluster#{i}", c) for i, c in enumerate(clusters)]))
    returned = [(f"returned[{i}]/{type(o).__name__}", sanitized(o)) for i, o in enumerate(RETURNED)]
    result["returned"] = len(returned)
    result["returned.hits"] = record(label, "returned", scan.Walk(NEEDLES, CLASSIFIER, prune_modules=PRUNE).run(returned))
    walk = scan.Walk(NEEDLES, CLASSIFIER, prune_modules=PRUNE).run([(f"{name}", exc) for name, exc in KEPT])
    result["exceptions"] = len(KEPT)
    result["exception.object"] = record(label, "exception.object", walk, only="object")
    record(label, "exception.frames (Q8, not counted)", walk, skip="object")
    texts = [(f"{name}/{where}", obj) for name, exc in KEPT for where, obj in texts_of(exc)]
    result["exception.texts"] = len(texts)
    result["exception.text.hits"] = scan_texts(label, "exception.text", texts)
    locals_hits = scan_texts(label, "exception.locals-text (Q8, not counted)", [(f"{name}/capture_locals", dict(texts_of(exc, locals_text=True)).get("capture_locals", "")) for name, exc in KEPT])
    result["Q8.locals-text.hits"] = locals_hits
    roots, live = scan.sdk_state(CLASSIFIER)
    held_by_frames = walk.ids  # everything a kept exception reaches, frames included: Q8 and the exception groups judge it
    roots = [(name, sanitized(obj)) if is_token(obj) else (name, obj) for name, obj in roots
             if not (name.startswith("live ") and (isinstance(obj, BaseException) or id(obj) in held_by_frames))]
    state_walk = scan.Walk(NEEDLES, CLASSIFIER, prune_modules=PRUNE).run(roots)
    result["state.roots"] = len(roots)
    result["state.live"] = live
    result["state"] = record(label, "state", state_walk, only="object")
    finished = [c for c in clusters if hasattr(c, "_transport")]  # a Cluster whose constructor failed has no transport, no endpoint, no repr
    result["clusters.unfinished"] = len(clusters) - len(finished)
    objs = sdk_objects([*finished, *[o for o in RETURNED if not is_token(o)]])
    reprs: list[tuple[str, object]] = []
    for i, obj in enumerate(objs[:20000]):
        for how in (repr, str):
            try:
                reprs.append((f"{type(obj).__name__}/{how.__name__}", how(obj)))
            except Exception as problem:  # noqa: BLE001
                fail("Q1", f"{how.__name__}() of {type(obj).__name__} raised {type(problem).__name__}")
    for obj in RETURNED:
        if is_token(obj):
            reprs += [("Token/repr", repr(obj)), ("Token/str", str(obj)), ("Token/format", format(obj))]
    result["repr.objects"] = len(objs)
    result["repr"] = scan_texts(label, "repr/str", reprs)
    if CAP is not None:
        result["capture"] = scan_texts(label, "capture", list(CAP.texts()))
        result["capture.records"] = len(CAP.records)
        result["capture.records.of.package"] = sum(1 for r in CAP.records if r.name == PACKAGE or r.name.startswith(PACKAGE + "."))
        result["capture.warnings"] = len(CAP.warnings)
        for w in CAP.warnings:
            say(f"  warning recorded: {w.category.__name__} at {Path(str(w.filename)).name}:{w.lineno}: {str(w.message)[:90]}")
        result["capture.thread_errors"] = len(CAP.thread_errors)
    if threads:
        rows = scan.thread_frames(NEEDLES, CLASSIFIER, threading.get_ident())
        found = 0
        for row in rows:
            for hit in row["hits"]:
                ROWS.append((label, f"thread {row['thread']}", hit.bucket, LABELS.get(hit.vid, hit.vid), hit.form, hit.place[-110:], hit.kind, hit.count))
                if hit.bucket in ("sdk-frame", "object"):
                    found += hit.count
        result["threads"] = len(rows)
        result["threads.sdk.hits"] = found
    return result


def judge_final(label: str, result: dict) -> None:
    say(f"{label}: " + ", ".join(f"{k}={v}" for k, v in result.items()))
    for key in ("cluster", "returned.hits", "exception.object", "exception.text.hits", "state", "repr", "capture", "threads.sdk.hits"):
        if key in result:
            expect(result[key] == 0, f"Q7 {label}", f"{key}: {result[key]} occurrence(s)")


# ---------------------------------------------------------------------------------------------------- the proof of the scan
class _Holder:
    def __init__(self, value):
        self.field = value


class Planted(Exception):
    pass


class _Repr:
    def __init__(self, text):
        self.text = text

    def __repr__(self):
        return self.text


def proof() -> None:
    """Plants a made-up key-shaped value in every place the pipeline scans, in every form. 0 missed, 0 false hits."""
    global NEEDLES, GUARD, CAP
    saved = (NEEDLES, GUARD, dict(LABELS), list(ROWS), list(CLUSTERS), list(RETURNED), list(KEPT), CAP, list(FAILURES))
    trials = missed = false_hits = 0
    places = ("cluster-attr", "returned", "state", "exc-message", "exc-cause", "exc-args", "exc-attr", "log-record", "warning",
              "stdout", "repr", "pickle", "frame-local")
    sdk_here = scan.Classifier(str(HERE), [])  # this file counts as "the SDK" for the frame trial
    try:
        meta = base64.urlsafe_b64encode(json.dumps({"version": 1, "cluster_id": "x" * 8, "note": os.urandom(24).hex()}).encode()).decode().rstrip("=")
        secret_bytes = os.urandom(32)
        secret = base64.urlsafe_b64encode(secret_bytes).decode().rstrip("=")
        planted = f"nca_v1.{meta}.{secret}"
        unplanted = f"nca_v1.{meta}.{base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip('=')}"
        pieces = {"whole": planted, "secret": secret, "secret.hex": secret_bytes.hex(), "secret.b64": base64.b64encode(secret_bytes).decode()}

        def forms(text: str) -> dict[str, str]:
            data = text.encode()
            return {
                "plain": text,
                "base64": base64.b64encode(data).decode(),
                "base64url-unpadded": base64.urlsafe_b64encode(data).decode().rstrip("="),
                "base64-offset1": base64.b64encode(b"x" + data).decode(),
                "base64-offset2": base64.b64encode(b"xy" + data).decode(),
                "hex-lower": data.hex(),
                "hex-upper": data.hex().upper(),
                "json": json.dumps(text)[1:-1],
                "url": urllib.parse.quote(text, safe=""),
            }

        def fresh() -> None:
            global NEEDLES, GUARD
            NEEDLES = scan.Needles()
            GUARD = scan.Guard(NEEDLES)
            LABELS.clear(); ROWS.clear(); CLUSTERS.clear(); RETURNED.clear(); KEPT.clear()
            register("planted", planted)
            register("planted.secret", secret)
            register("planted.secret.hex", secret_bytes.hex())
            register("planted.secret.b64", base64.b64encode(secret_bytes).decode())
            register("unplanted", unplanted)

        def captured(action) -> int:
            capture = scan.Capture()
            capture.start()
            try:
                action()
            finally:
                capture.stop()
            walk = scan.Walk(NEEDLES, CLASSIFIER)
            walk.run([(name, obj) for name, obj in capture.texts()])
            return record("proof", "capture", walk)

        for piece_name, piece in pieces.items():
            for form_name, form in forms(piece).items():
                for place in places:
                    trials += 1
                    fresh()
                    hits = 0
                    try:
                        if place == "cluster-attr":
                            hits = record("proof", "cluster", scan.Walk(NEEDLES, CLASSIFIER).run([("Cluster", _Holder([form]))]))
                        elif place == "returned":
                            hits = record("proof", "returned", scan.Walk(NEEDLES, CLASSIFIER).run([("returned", sanitized(_Holder({"a": (form,)})))]))
                        elif place == "state":
                            hits = record("proof", "state", scan.Walk(NEEDLES, CLASSIFIER).run([("module global", {"cache": [form]})]), only="object")
                        elif place == "exc-message":
                            hits = scan_texts("proof", "exception.text", texts_of(Planted(f"failed: {form} (end)")))
                        elif place == "exc-cause":
                            try:
                                try:
                                    raise Planted(f"cause {form}")
                                except Planted as inner:
                                    raise RuntimeError("outer") from inner
                            except RuntimeError as outer:
                                hits = scan_texts("proof", "exception.text", texts_of(outer))
                        elif place == "exc-args":
                            hits = scan_texts("proof", "exception.text", texts_of(Planted("m", form.encode())))
                        elif place == "exc-attr":
                            exc = Planted("m")
                            exc.detail = {"k": [form]}
                            hits = scan_texts("proof", "exception.text", texts_of(exc))
                        elif place == "log-record":
                            hits = captured(lambda: logging.getLogger(f"{PACKAGE}.proof").debug("sent %s", form))
                        elif place == "warning":
                            import warnings as _w
                            hits = captured(lambda: _w.warn(f"note {form}"))
                        elif place == "stdout":
                            hits = captured(lambda: print(form))
                        elif place == "repr":
                            hits = scan_texts("proof", "repr/str", [("repr", repr(_Repr(f"X({form})")))])
                        elif place == "pickle":
                            hits = scan_texts("proof", "exception.text", [("pickle", pickle.dumps(Planted(form)))])
                        elif place == "frame-local":
                            def inner_frame(local=form):
                                try:
                                    raise Planted("x")
                                except Planted as caught:
                                    return caught
                            hits = record("proof", "frames", scan.Walk(NEEDLES, sdk_here).run([("exc", inner_frame())]), only="sdk-frame")
                    except Exception as problem:  # noqa: BLE001
                        hits = -1
                        print(f"proof trial {piece_name}/{form_name}/{place} raised {type(problem).__name__}", file=sys.__stdout__)
                    if hits <= 0:
                        missed += 1
                        print(f"proof: MISSED {piece_name}/{form_name}/{place}", file=sys.__stdout__)
                    if any(row[3] == "unplanted" for row in ROWS):
                        false_hits += 1
        fresh()
        clean = record("proof", "clean", scan.Walk(NEEDLES, CLASSIFIER).run([("clean", [meta, "ordinary text", object()])]))
        unplanted_alone = record("proof", "unplanted", scan.Walk(NEEDLES, CLASSIFIER).run([("x", ["nothing here"])]))
    finally:
        NEEDLES, GUARD, labels, rows, clusters, returned, kept, CAP, failures = saved
        LABELS.clear(); LABELS.update(labels)
        ROWS[:] = rows
        CLUSTERS[:] = clusters; RETURNED[:] = returned; KEPT[:] = kept
        FAILURES[:] = failures
    say(f"proof: {trials} trials ({len(pieces)} pieces x 9 forms x {len(places)} places), {missed} missed, {false_hits} false hits, {clean + unplanted_alone} hits on the clean state")
    if trials == 0 or missed or false_hits or clean or unplanted_alone:
        say("the proof of the scan failed: the run is void")
        raise SystemExit(3)


# ---------------------------------------------------------------------------------------------------- scripted endpoint
STATUS = {"id": CLUSTER_ID, "name": "t", "revision": 1, "leader_id": None, "voter_ids": [], "quorum_available": True,
          "machine_count": 0, "app_count": 0, "pod_count": 0}
DEPLOYMENT = {"id": "dep-1", "kind": "batch", "resource_id": "web", "app_id": None, "revision": 3, "action": "created", "changes": []}
APP_DOC = {"id": "web", "image": "nginx", "port": 80}
RUN = {"id": "report:1", "job_id": "report", "trigger": "manual", "revision": 2, "attempt": 1, "state": "pending",
       "created_at": 1765275243000, "attempts": []}
LOG_LINE = {"timestamp": 1765275243000, "app_id": "web", "pod_id": "web:0:4711", "stream": "stdout", "message": "hi"}
EVENT = {"id": 1, "cursor": 1, "type": "app.created", "timestamp": 1700000000001, "cluster_id": CLUSTER_ID,
         "app_id": "web", "machine_id": None, "data": {}}

WIRE_CODES = {"invalid", "unauthenticated", "forbidden", "not_found", "conflict", "unavailable", "incompatible_api", "unknown_outcome",
              "cursor_expired", "internal", "timeout", "deployment", "transport", "invalid_response", "error"}
FORMS = ("plain", "json", "repr", "b64", "b64url", "hex", "hexup", "json2", "bare", "secret")
ECHOED: dict[str, bool] = {}
ALL_REQUESTS: list = []


def blob_of(req, form: str) -> str:
    pairs = list(req.headers)
    block = "\r\n".join(f"{k}: {v}" for k, v in pairs)
    auth = next(v for k, v in pairs if k.lower() == "authorization")
    key = auth.split(" ", 1)[1]
    secret = key.split(".")[2]
    return {
        "plain": block,
        "json": json.dumps(dict(pairs)),
        "repr": repr(pairs),
        "b64": base64.b64encode(block.encode()).decode(),
        "b64url": base64.urlsafe_b64encode(auth.encode()).decode().rstrip("="),
        "hex": block.encode().hex(),
        "hexup": block.encode().hex().upper(),
        "json2": json.dumps(json.dumps({"request": {"method": req.method, "target": req.target, "headers": dict(pairs)}})),
        "bare": key,
        "secret": secret + " / " + _b64url_decode(secret).hex() + " / " + base64.b64encode(_b64url_decode(secret)).decode(),
    }[form]


def echo(case: str, status: int, code: str, form: str, where: str = "message", retry_after: bool = False):
    """An answer function for ``ep.on``: an error whose text echoes this request's headers in ``form``."""
    def answer(req):
        blob = blob_of(req, form)
        envelope = {"code": code, "message": f"rejected; the request was: {blob}", "request_id": "req_echo_1"}
        headers = None
        if where == "all":
            envelope["path"] = blob
            envelope["request_id"] = "req_" + blob
            headers = {"X-Request-Id": req.header("Authorization").split(" ", 1)[1]}
        elif where == "code":
            envelope["code"] = blob
        body = {"error": envelope}
        ECHOED[case] = bool(NEEDLES.find(json.dumps(body)))
        return ok(body, status=status, headers=headers)
    return answer


def snapshot(ep: Endpoint) -> None:
    ALL_REQUESTS.extend(ep.log)
    ep.clear()


ANY = object()  # the class is whatever ContainerAppsError the daemon gives; reported, not judged


def run_case(case: str, want, call, *, code: str | None = None, cluster=None, ep: Endpoint | None = None, echoed: bool = True):
    """Runs ``call`` and records the outcome: the class must be exactly ``want`` (None: the call must succeed)."""
    started = time.monotonic()
    exc: BaseException | None = None
    result = None
    try:
        result = call()
    except BaseException as caught:  # noqa: BLE001
        exc = caught
    took = time.monotonic() - started
    got = type(exc).__name__ if exc is not None else "ok"
    wanted = "any" if want is ANY else (want.__name__ if want is not None else "ok")
    good = (exc is None or isinstance(exc, errors.ContainerAppsError)) if want is ANY else ((type(exc) is want) if want is not None else exc is None)
    masked = bool(exc is not None and "***" in str(exc))
    if exc is not None:
        KEPT.append((case, exc))
    if result is not None:
        RETURNED.append(result)
    hits = checkpoint(case, exc, cluster)
    if result is not None:
        hits += scan_texts(case, "returned", [(case, sanitized(result))])
    code_text = getattr(exc, "code", "")
    CASE_ROWS.append((case, wanted, got, code_text if code_text in WIRE_CODES else "<code>", getattr(exc, "status", ""), ECHOED.get(case, ""), masked, hits))
    expect(good, case, f"class {got}, wanted {wanted}")
    if code is not None and exc is not None:
        expect(getattr(exc, "code", None) == code, case, f"code {getattr(exc, 'code', None)!r}, wanted {code!r}")
    if hits:
        fail(case, f"{hits} occurrence(s) of a secret")
    if echoed and case in ECHOED:
        expect(ECHOED[case], case, "the scripted answer did not carry a needle: the case proves nothing")
        expect(masked or exc is None, case, "the echo was in the answer, but the exception holds no mask marker")
    shown = getattr(exc, "code", "")
    say(f"  {case}: {got}{' ' + (shown if shown in WIRE_CODES else '<code>') if exc is not None else ''} ({took:.1f} s) hits {hits}")
    return exc, result


def plain_peer():
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)

    def loop():
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            with contextlib.suppress(OSError):
                conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 5\r\n\r\nplain")
            conn.close()

    threading.Thread(target=loop, daemon=True).start()
    return srv, srv.getsockname()[1]


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def scripted() -> None:
    say("scripted part")
    V, A, F, N, C, U, T = (errors.ValidationError, errors.AuthenticationError, errors.ForbiddenError, errors.NotFoundError,
                           errors.ConflictError, errors.UnavailableError, errors.TransportError)
    with Endpoint(names=["localhost"]) as ep, Endpoint(names=["localhost"]) as other:
        register_key("admin", ep.api_key)
        register_key("other-endpoint-key", other.api_key)  # a second cluster's key: never in this cluster's traffic
        K = ep.api_key
        # the secrets of the tokens the endpoint will issue
        token_key = KEYS.make_key(ep.ca_pem, cluster_id=ep.cluster_id, token_id="tok-aaaa1111")
        join_secret = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
        bearer = f"nca_tok_{os.urandom(6).hex()}_{join_secret}"
        join_value = "ncaj_" + base64.urlsafe_b64encode(json.dumps({"v": 1, "bearer": bearer, "endpoint": ep.url}).encode()).decode().rstrip("=")
        join_boot = f"#!/bin/sh\nset -eu\ncurl -fsSL {ep.url}/install | sh -s -- join --token {join_value}\n"
        register_key("token.read", token_key.text)
        register_join("token.join", join_value, join_boot)

        def cluster(timeout="30s", key=None):
            return make_cluster(ep.url, api_key=key or K, timeout=timeout)

        # ---- success paths
        say(" success paths")
        c = cluster()
        ep.on("GET", "/v3/cluster/status", ok(STATUS))
        ep.on("POST", "/v3/deploy", ok(DEPLOYMENT))
        ep.on("GET", "/v3/apps", ok({"items": [APP_DOC], "next_page_token": None}))
        ep.on("POST", "/v3/jobs/report/runs", ok(RUN))
        ep.on("GET", "/v3/apps/web/logs", stream([LOG_LINE]))
        ep.on("GET", "/v3/events", stream([EVENT], end=False, hold=1.0))
        ep.on("PUT", "/v3/secrets/*", ok({"name": "db-password", "version": 1, "updated_at": 1765275243000}))
        run_case("success status", None, c.status, cluster=c)
        run_case("success deploy", None, lambda: c.deploy(nca.App("web", image="nginx", port=80)), cluster=c)
        run_case("success apps.list", None, c.apps.list, cluster=c)
        run_case("success jobs.run", None, lambda: c.jobs.run("report"), cluster=c)
        run_case("success apps.logs", None, lambda: list(c.apps.logs("web")), cluster=c)

        def watch_one():
            w = c.watch(cursor=0)
            RETURNED.append(w)
            try:
                return [next(iter(w))]
            finally:
                w.close()
        run_case("success watch", None, watch_one, cluster=c)
        run_case("success secrets.set", None, lambda: c.secrets.set("db-password", "not-a-secret-value-1"), cluster=c)
        # tokens: an API key and a join token, issued and confirmed (their needles exist before the first call that could leak them)
        issued = {"expires_at": 1765275243000 + 900000, "uses_left": None, "workloads": []}
        ep.on("POST", "/v3/tokens", ok({"id": "tok-aaaa1111", "scope": "read", "value": token_key.text, "bootstrap": None, **issued}))
        ep.on("POST", "/v3/machines:invite", ok({"id": "join-bbbb2222", "scope": "join-as-worker", "value": join_value, "bootstrap": join_boot, **issued, "uses_left": 1}))
        ep.on("POST", "/v3/tokens/*", ok({}))
        ep.on("GET", "/v3/tokens", ok({"items": [{"id": "tok-aaaa1111", "scope": "read", **issued}], "next_page_token": None}))
        _, token = run_case("success tokens.create", None, lambda: c.tokens.create(scope="read", expires_in="1h"), cluster=c)
        _, invite = run_case("success machines.invite", None, lambda: c.machines.invite(role="worker"), cluster=c)
        say(" token attributes: value equals the issued key: %s; bootstrap equals the issued script: %s; repr shows ***: %s"
            % (token.value == token_key.text, invite.bootstrap == join_boot, "***" in repr(token) and "***" in repr(invite)))
        expect(token.value == token_key.text and invite.value == join_value and invite.bootstrap == join_boot, "Q1", "a Token does not hold what was issued")
        expect(NEEDLES.find(repr(token)) == [] and NEEDLES.find(repr(invite)) == [] and NEEDLES.find(str(invite)) == [] and NEEDLES.find(f"{token}") == [],
               "Q1", "repr/str of a Token shows value or bootstrap")
        expect("***" in repr(token) and "***" in repr(invite), "Q1", "repr of a Token shows no mask marker")
        run_case("success tokens.list", None, c.tokens.list, cluster=c)
        # a Cluster that uses the issued key; its own requests carry it, and only in Authorization
        ct = cluster(key=token_key.text)
        run_case("success status with the token as api_key", None, ct.status, cluster=ct)
        snapshot(ep)
        for form in ("plain", "b64"):
            case = f"validation, issued key as api_key {form}"
            ct = cluster(key=token_key.text)
            ep.on("*", "/v3/*", echo(case, 400, "invalid", form))
            run_case(case, V, lambda: ct.apps.get("web"), code="invalid", cluster=ct)
            snapshot(ep)

        # ---- the endpoint echoes request headers in its errors (server errors, validation errors by the endpoint)
        say(" errors answered by the endpoint, with the request's headers echoed")
        wire = [
            ("validation", V, 400, "invalid", lambda cl: cl.apps.get("web")),
            ("authentication", A, 401, "unauthenticated", lambda cl: cl.jobs.list()),
            ("forbidden", F, 403, "forbidden", lambda cl: cl.secrets.list()),
            ("not_found", N, 404, "not_found", lambda cl: cl.apps.get("web")),
            ("conflict", C, 409, "conflict", lambda cl: cl.apps.remove("web")),
            ("internal", errors.ContainerAppsError, 500, "internal", lambda cl: cl.jobs.list()),
        ]
        for name, cls, status, code, call in wire:
            for form in FORMS:
                case = f"{name} {form}"
                cl = cluster()
                ep.on("*", "/v3/*", echo(case, status, code, form, "all" if form == "plain" else "message"))
                run_case(case, cls, lambda: call(cl), code=code, cluster=cl)
            snapshot(ep)
        # an unknown code: the code field itself carries the echo
        for form in ("plain", "b64", "hex", "hexup"):
            case = f"unknown code {form}"
            cl = cluster()
            ep.on("*", "/v3/*", echo(case, 418, "teapot", form, "code"))
            run_case(case, errors.ContainerAppsError, lambda: cl.jobs.list(), cluster=cl)
        snapshot(ep)
        # 503: retried, ends as UnavailableError; 504 on a non-repeatable write: UnknownOutcomeError; 410 incompatible_api poisons the client
        for form in ("plain", "b64"):
            case = f"unavailable {form}"
            cl = cluster("2s")
            ep.on("*", "/v3/*", echo(case, 503, "unavailable", form))
            run_case(case, U, lambda: cl.jobs.list(), code="unavailable", cluster=cl)
            snapshot(ep)
        for form in ("plain", "hex", "hexup"):
            case = f"unknown_outcome {form}"
            cl = cluster("2s")
            ep.on("*", "/v3/*", echo(case, 504, "unknown_outcome", form))
            run_case(case, errors.UnknownOutcomeError, lambda: cl.apps.restart("web"), code="unknown_outcome", cluster=cl)
            snapshot(ep)
        case = "incompatible_api plain"
        cl = cluster()
        ep.on("*", "/v3/*", echo(case, 410, "incompatible_api", "plain"))
        run_case(case, U, lambda: cl.jobs.list(), cluster=cl)
        run_case("incompatible_api later call", U, lambda: cl.status(), cluster=cl, echoed=False)
        snapshot(ep)
        for form in ("plain", "b64url"):
            case = f"cursor_expired {form}"
            cl = cluster()
            ep.on("*", "/v3/*", echo(case, 410, "cursor_expired", form))

            def watch_expired():
                w = cl.watch(cursor=1)
                RETURNED.append(w)
                try:
                    next(iter(w))
                finally:
                    w.close()
            run_case(case, errors.CursorExpiredError, watch_expired, code="cursor_expired", cluster=cl)
            snapshot(ep)
        # waits: a drain that timed out, a run that did not end, a deployment that failed or was superseded
        for form in ("plain", "b64", "hex", "hexup"):
            case = f"wait timeout (drain) {form}"
            cl = cluster()
            drain_answers = {}

            def drain_answer(req, case=case, form=form):
                blob = blob_of(req, form)
                body = {"state": "failed", "reason": "timeout", "message": f"drain gave up; request was: {blob}"}
                ECHOED[case] = bool(NEEDLES.find(json.dumps(body)))
                return ok(body)
            ep.on("POST", "/v3/machines/*", drain_answer)
            run_case(case, errors.WaitTimeoutError, lambda: cl.machines.drain("00000000000000a1", timeout="5s"), code="timeout", cluster=cl)
            snapshot(ep)
        for form in ("plain", "b64url"):
            for state in ("failed", "superseded"):
                case = f"deployment {state} {form}"
                cl = cluster()
                ep.on("POST", "/v3/deploy", ok(DEPLOYMENT))

                def dep_answer(req, case=case, form=form, state=state):
                    body = {"deployment_id": "dep-1", "revision": 3, "state": state, "apps": [], "message": "rollout stopped; request was: " + blob_of(req, form)}
                    ECHOED[case] = bool(NEEDLES.find(json.dumps(body)))
                    return ok(body)
                ep.on("GET", "/v3/deployments/*", dep_answer)

                def deploy_and_wait(cl=cl):
                    dep = cl.deploy(nca.App("web", image="nginx", port=80))
                    RETURNED.append(dep)
                    return dep.wait_ready(timeout="10s")
                run_case(case, errors.DeploymentError, deploy_and_wait, code="deployment", cluster=cl)
                snapshot(ep)
        case = "wait timeout (run) b64"
        cl = cluster()

        def run_answer(req, case=case):
            blob = blob_of(req, "b64")
            body = {**RUN, "state": "running " + blob[:200]}
            ECHOED[case] = bool(NEEDLES.find(json.dumps(body)))
            return ok(body)
        ep.on("GET", "/v3/jobs/runs/*", run_answer)
        ep.on("GET", "/v3/*", run_answer)
        run_case(case, errors.WaitTimeoutError, lambda: cl.jobs.runs.wait("report:1", timeout="3s"), cluster=cl, echoed=False)
        snapshot(ep)

        # ---- a token's own secrets echoed by the endpoint where the SDK confirms it
        say(" a token's value, bootstrap and secret echoed where the SDK confirms the token")
        token_texts = {"key": token_key.text, "join": join_value, "bootstrap": join_boot, "bearer": bearer, "bsecret": join_secret}
        for what, make, scope in (("tokens.create", lambda cl: cl.tokens.create(scope="read", expires_in="1h"), "key"),
                                  ("machines.invite", lambda cl: cl.machines.invite(role="worker"), "join")):
            for form in (("plain", "json", "b64", "hex", "hexup") if scope == "key" else ("plain", "json", "b64", "hex", "hexup", "bsecret", "bootstrap", "bearer")):
                case = f"confirm refused ({what}) {form}"
                cl = cluster()
                ep.on("POST", "/v3/tokens", ok({"id": "tok-aaaa1111", "scope": "read", "value": token_key.text, "bootstrap": None, **issued}))
                ep.on("POST", "/v3/machines:invite", ok({"id": "join-bbbb2222", "scope": "join-as-worker", "value": join_value, "bootstrap": join_boot, **issued, "uses_left": 1}))

                def confirm_answer(req, case=case, form=form, scope=scope):
                    value = token_texts[scope]
                    text = {"plain": value, "json": json.dumps({"token": value, **({"bootstrap": token_texts["bootstrap"]} if scope == "join" else {})}),
                            "b64": base64.b64encode(value.encode()).decode(), "hex": value.encode().hex(), "hexup": value.encode().hex().upper(),
                            "bsecret": token_texts["bsecret"], "bootstrap": token_texts["bootstrap"], "bearer": token_texts["bearer"]}[form]
                    body = {"error": {"code": "conflict", "message": "cannot confirm: " + text, "request_id": "req_confirm"}}
                    ECHOED[case] = bool(NEEDLES.find(json.dumps(body)))
                    return ok(body, status=409)
                ep.on("POST", "/v3/tokens/*", confirm_answer)
                run_case(case, C, lambda: make(cl), code="conflict", cluster=cl)
                snapshot(ep)
        for what, make in (("tokens.create", lambda cl: cl.tokens.create(scope="read", expires_in="1h")),
                           ("machines.invite", lambda cl: cl.machines.invite(role="worker"))):
            case = f"confirm cut on every attempt ({what})"
            cl = cluster("2s")
            ep.on("POST", "/v3/tokens", ok({"id": "tok-aaaa1111", "scope": "read", "value": token_key.text, "bootstrap": None, **issued}))
            ep.on("POST", "/v3/machines:invite", ok({"id": "join-bbbb2222", "scope": "join-as-worker", "value": join_value, "bootstrap": join_boot, **issued, "uses_left": 1}))
            ep.on("POST", "/v3/tokens/*", cut(ok({}), 20))
            run_case(case, T, lambda: make(cl), cluster=cl, echoed=False)
            snapshot(ep)

        # ---- the transport: TLS failure, timeout, cut, refused connection, redirect, malformed answer, closed client
        say(" transport errors")
        before = other.failed_connections
        cl = make_cluster(other.url, api_key=K, timeout="2s")  # the key of ep, an endpoint whose certificate is of another CA
        run_case("TLS: certificate of another CA", T, cl.status, cluster=cl, echoed=False)
        expect(len(other.log) == 0, "Q4", f"the endpoint of another CA logged {len(other.log)} request(s) of the key's cluster")
        expect(other.failed_connections > before, "Q4", "the TLS failure case made no connection to the other endpoint (the case proves nothing)")
        srv, port = plain_peer()
        cl = make_cluster(f"https://127.0.0.1:{port}", api_key=K, timeout="2s")
        run_case("TLS: plain text where TLS was expected", T, cl.status, cluster=cl, echoed=False)
        srv.close()
        cl = make_cluster(f"https://127.0.0.1:{closed_port()}", api_key=K, timeout="2s")
        run_case("refused connection", T, cl.status, cluster=cl, echoed=False)
        for how in ("fin", "reset"):
            cl = cluster("2s")
            ep.on("GET", "/v3/*", cut(ok({"items": [], "next_page_token": None}), 20, how=how))
            run_case(f"cut on every attempt ({how})", T, cl.apps.list, cluster=cl, echoed=False)
            snapshot(ep)
        cl = cluster("1s")
        ep.on("GET", "/v3/*", stall(30, ok({"items": [], "next_page_token": None})))
        run_case("timeout: the answer stalls", T, cl.apps.list, cluster=cl, echoed=False)
        snapshot(ep)
        cl = cluster("1s")
        ep.on("POST", "/v3/*", cut(ok({}), 20))
        run_case("cut on every attempt, non-repeatable write", errors.UnknownOutcomeError, lambda: cl.apps.restart("web"), cluster=cl, echoed=False)
        snapshot(ep)
        # a redirect to the other endpoint is never followed (and the key never goes there)
        n_other = len(other.log)
        for form in ("plain", "bare"):
            case = f"redirect {form}"
            cl = cluster()

            def redirect(req, case=case, form=form):
                blob = blob_of(req, form)
                ECHOED[case] = bool(NEEDLES.find(blob))
                return ok({"moved": blob}, status=302, headers={"Location": other.url + "/v3/cluster/status?echo=" + urllib.parse.quote(blob[:80])})
            ep.on("*", "/v3/*", redirect)
            run_case(case, T, cl.status, cluster=cl, echoed=False)
            snapshot(ep)
        expect(len(other.log) == n_other, "Q4", "a redirect was followed to the other endpoint")
        for form in ("plain", "b64"):
            case = f"malformed answer {form}"
            cl = cluster()

            def malformed(req, case=case, form=form):
                blob = blob_of(req, form)
                ECHOED[case] = bool(NEEDLES.find(blob))
                return ok({"echo": blob, "state": blob})
            ep.on("*", "/v3/*", malformed)
            run_case(case, T, cl.status, cluster=cl, echoed=False)
            snapshot(ep)
        case = "not JSON answer"
        cl = cluster()
        ep.on("*", "/v3/*", lambda req: ok(("<html>" + blob_of(req, "plain") + "</html>").encode(), status=200))
        run_case(case, T, cl.status, cluster=cl, echoed=False)
        snapshot(ep)
        cl = cluster()
        cl.close()
        run_case("closed client", T, cl.status, cluster=cl, echoed=False)

        # ---- validation errors found locally, and the key given where something else belongs
        say(" validation errors found locally; a malformed key; the key given where a name belongs")
        prefix, meta, secret = K.split(".")
        meta_v2 = base64.urlsafe_b64encode(json.dumps({**json.loads(_b64url_decode(meta)), "version": 2}).encode()).decode().rstrip("=")
        wrong_secret = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
        register("variant.v2-metadata", meta_v2)
        malformed_keys = {
            "wrong prefix": f"nca_v2.{meta}.{secret}",
            "no prefix": f"{meta}.{secret}",
            "a fourth part": f"{K}.extra",
            "truncated": K[:-6],
            "secret part not base64url": f"{prefix}.{meta}.{secret[:10]}!{secret[10:]}",
            "non-ASCII": K + "é",
            "metadata version 2": f"{prefix}.{meta_v2}.{secret}",
            "metadata twice": f"{prefix}.{meta}{meta}.{secret}",
            "leading text": "Bearer " + K,
            "join token": join_value,
            "bare bearer": bearer,
            "swapped parts": f"{prefix}.{secret}.{meta}",
            "spaces inside": f"{prefix}.{meta} .{secret}",
            "empty secret": f"{prefix}.{meta}.",
        }
        for name, text in malformed_keys.items():
            run_case(f"malformed key: {name}", V, lambda text=text: make_cluster(ep.url, api_key=text), code="invalid", echoed=False)
        for name, value in (("bytes", K.encode()), ("int", 7), ("list", [K]), ("None", None)):
            run_case(f"malformed key: type {name}", V, lambda value=value: make_cluster(ep.url, api_key=value), echoed=False)
        run_case("key given as the endpoint", V, lambda: make_cluster(K, api_key=K), echoed=False)
        run_case("key given as the timeout", V, lambda: make_cluster(ep.url, api_key=K, timeout=K), echoed=False)
        run_case("endpoint given as the key, key as the endpoint", V, lambda: make_cluster(K, api_key=ep.url), echoed=False)
        c = cluster()
        for name, call in (("apps.get", lambda: c.apps.get(K)), ("apps.remove", lambda: c.apps.remove(K)), ("secrets.set name", lambda: c.secrets.set(K, "x")),
                           ("secrets.get", lambda: c.secrets.get(K)), ("jobs.get", lambda: c.jobs.get(K)), ("machines.get", lambda: c.machines.get(K + " ")),
                           ("volumes.get", lambda: c.volumes.get(K + " ")), ("webhooks.get", lambda: c.webhooks.get(K)),
                           ("tokens.revoke", lambda: c.tokens.revoke(K + " ")), ("apps.logs", lambda: c.apps.logs(K)),
                           ("deploy(App name)", lambda: c.deploy(nca.App(K, image="nginx", port=80))),
                           ("secrets.set with the key as value", lambda: c.secrets.set("Not A Name", K)),
                           ("tokens.create scope", lambda: c.tokens.create(scope=K)), ("machines.invite role", lambda: c.machines.invite(role=K)),
                           ("machines.invite labels", lambda: c.machines.invite(role="worker", labels={K: K}))):
            run_case(f"the key as an argument: {name}", V, call, echoed=False, code="invalid")
        # the Cluster built from the environment
        saved = {n: os.environ.get(n) for n in ("NCA_ENDPOINT", "NCA_API_KEY")}
        try:
            os.environ["NCA_ENDPOINT"] = ep.url
            os.environ["NCA_API_KEY"] = K + "x extra"
            run_case("Cluster.from_env with a malformed key", V, lambda: nca.Cluster.from_env(), echoed=False)
            os.environ["NCA_API_KEY"] = " "
            run_case("Cluster.from_env with an empty key", V, lambda: nca.Cluster.from_env(), echoed=False)
            os.environ["NCA_API_KEY"] = K
            run_case("Cluster.from_env with the key", None, lambda: nca.Cluster.from_env(), echoed=False)
        finally:
            for n, v in saved.items():
                if v is None:
                    os.environ.pop(n, None)
                else:
                    os.environ[n] = v
        snapshot(ep)

        # ---- Q4: the requests the endpoint saw
        check_requests(ALL_REQUESTS, {K: "admin", token_key.text: "token.read"}, [("admin", K), ("token.read", token_key.text), ("token.join", join_value)])
        classes = collections.Counter(type(exc).__name__ for _, exc in KEPT)
        say(" classes raised (exact): " + ", ".join(f"{k} {v}" for k, v in sorted(classes.items())))
        for cls in (errors.ContainerAppsError, V, A, F, N, C, U, T, errors.UnknownOutcomeError, errors.WaitTimeoutError, errors.DeploymentError, errors.CursorExpiredError):
            expect(any(type(exc) is cls for _, exc in KEPT), "Q2", f"no exception of class {cls.__name__} was raised")
        say(" the final search")
        judge_final("scripted final", final_scan("scripted"))


def check_requests(requests, bearers: dict, secrets: list) -> None:
    """Q4: the key a request carries is in its Authorization header and nowhere else; no other secret is in a request."""
    n = bad = unknown = 0
    per = collections.Counter()
    for req in requests:
        n += 1
        auth = req.header("Authorization") or ""
        who = bearers.get(auth.split(" ", 1)[1]) if auth.startswith("Bearer ") else None
        if who is None:
            unknown += 1
        per[who] += 1
        places = [("target", req.target), ("body", req.body)] + [(f"header {k}", v) for k, v in req.headers if k.lower() != "authorization"]
        for place, value in places:
            found = NEEDLES.find(value)
            if found:
                bad += 1
                ROWS.append(("requests", "request " + place, "wire", ",".join(sorted({LABELS[v] for v, _f, _n in found})), "", f"{req.method} {req.path}", "", sum(n_ for _v, _f, n_ in found)))
        # in Authorization: exactly "Bearer <the key of this Cluster>", which contains only this key's own pieces
        hits = {LABELS[v] for v, _f, _n in NEEDLES.find(auth)}
        if who is not None and not all(label.startswith(who + ".") for label in hits):
            bad += 1
            ROWS.append(("requests", "request Authorization", "wire", ",".join(sorted(hits)), "", f"{req.method} {req.path}", "", 1))
    say(f" requests: {n} logged, {unknown} with an Authorization that is not a known key, {bad} with a secret outside its place; per key {dict((k or '?', v) for k, v in per.items())}")
    expect(n > 0 and unknown == 0, "Q4", f"{unknown} of {n} requests carried an unknown Authorization")
    expect(bad == 0, "Q4", f"{bad} request(s) carry a secret outside the Authorization header (or another key in it)")


# ---------------------------------------------------------------------------------------------------- the live part
def live() -> None:
    import live as livemod  # shared/live.py: the admin key and the addresses of the fixture cluster

    say("live part")
    started_at = int(time.time())
    key = livemod.api_key()
    register_key("admin", key)
    endpoint_url = f"https://{livemod.ip_of('m2')}:{livemod.ADMIN_PORT}"
    work = Path(os.environ.get("PYSEC004_WORK", str(Path.home() / "nca123" / "pysec004-work")))
    (work / "e2e-scratch").mkdir(parents=True, exist_ok=True)
    os.environ.update(NCA_ENDPOINT=endpoint_url, NCA_API_KEY=key, NCA_FIXTURE_IMAGE=f"{livemod.SUBNET}.29:5000/live/busybox:stable",
                      PYCMP5_EXPECTED=str(HELPERS / "PYCOR-012" / "expected.txt"), PYCMP5_WORK=str(work / "e2e-scratch"))
    import e2e  # noqa: PLC0415  (reads the environment at import)

    # every public call is hooked before e2e counts them: its exceptions are kept, its results kept, issued tokens registered
    owners = {name: getattr(nca, name) for name in dir(nca) if isinstance(getattr(nca, name), type)}
    from nabedra_container_apps.aws import IAM  # noqa: PLC0415
    owners["IAM"] = IAM
    hooked = 0
    for line in e2e.EXPECTED.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(" | ")]
        owner, name, kind = parts[0], parts[1], parts[2]
        if kind not in ("method", "classmethod", "classcall"):
            continue
        cls = owners[owner]
        label = f"{owner}.{name}"
        original = next(vars(base)[name] for base in cls.__mro__ if name in vars(base))

        def hook(function, label=label):
            @functools.wraps(function)
            def hooked_call(*args, **kwargs):
                try:
                    result = function(*args, **kwargs)
                except BaseException as caught:  # noqa: BLE001
                    KEPT.append((f"suite {label}", caught))
                    raise
                if result is not None:
                    RETURNED.append(result)
                    if is_token(result):
                        register_token(f"token.{len(RETURNED)}", result)
                return result
            return hooked_call

        if isinstance(original, classmethod):
            setattr(cls, name, classmethod(hook(original.__func__)))
        elif isinstance(original, staticmethod):
            setattr(cls, name, staticmethod(hook(original.__func__)))
        else:
            setattr(cls, name, hook(original))
        hooked += 1
    say(f" {hooked} public calls hooked")
    # a checkpoint after every check of the suite
    for i, function in enumerate(e2e.STEPS):
        def wrapped(function=function):
            try:
                return function()
            finally:
                alive = [c for c in gc.get_objects() if type(c) is nca.Cluster]
                hits = checkpoint(f"suite {function.__name__.upper()}", None, None)
                hits += record(f"suite {function.__name__.upper()}", "cluster", scan.Walk(NEEDLES, CLASSIFIER, prune_modules=PRUNE).run([(f"Cluster#{j}", c) for j, c in enumerate(alive)]))
                hits += scan_texts(f"suite {function.__name__.upper()}", "exception.text", [(f"{n}/{w}", o) for n, e in KEPT[-40:] for w, o in texts_of(e)])
                say(f"  checkpoint after {function.__name__.upper()}: {len(alive)} Cluster(s) alive, {len(KEPT)} exceptions kept, {len(LABELS)} needle pieces, hits {hits}")
                if hits:
                    fail(f"Q7 {function.__name__.upper()}", f"{hits} occurrence(s)")
        functools.update_wrapper(wrapped, function)
        e2e.STEPS[i] = wrapped
    sys.argv = ["e2e.py", "--out", str(OUT / "e2e.json")]
    e2e_exit = e2e.main()
    say(f" the suite exited {e2e_exit}")
    summary = json.loads((OUT / "e2e.json").read_text())
    say(f" the suite: {summary['passed']} of {summary['plan']} checks passed, {summary['calls_invoked']} of {summary['calls_total']} public calls invoked, failed {sorted(summary['failed'])}, not run {summary['not_run']}")
    expect(summary["passed"] == summary["plan"] and summary["calls_invoked"] == summary["calls_total"], "Q6", f"the suite did not pass whole: failed {sorted(summary['failed'])}, calls never {summary['calls_never']}")

    # errors only the real daemon answers or the network gives, with the real key
    say(" extra errors against the daemon")
    admin = make_cluster(endpoint_url, api_key=key, timeout="10s")
    run_case("live refused connection", errors.TransportError, make_cluster(f"https://{livemod.ip_of('m2')}:7401", api_key=key, timeout="2s").status, echoed=False)
    run_case("live deploy that names a secret that does not exist", ANY,
             lambda: admin.deploy(nca.App("pysec004-x", image=os.environ["NCA_FIXTURE_IMAGE"], env={"A": nca.Secret("pysec004-nothing")}, reserved_cpu=0.05, reserved_memory="32Mi")), echoed=False, cluster=admin)
    run_case("live not found", errors.NotFoundError, lambda: admin.apps.get("pysec004-nothing"), echoed=False, cluster=admin)
    wrong = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    kp = key.split(".")
    register("variant.wrong-secret", wrong)
    with make_cluster(endpoint_url, api_key=f"{kp[0]}.{kp[1]}.{wrong}", timeout="10s") as wc:
        run_case("live wrong key", errors.AuthenticationError, wc.status, echoed=False, cluster=wc)
    # classes that the daemon gives only to a call the suite does not make: a run that does not end, a rollout that does not get ready
    small = {"reserved_cpu": 0.05, "reserved_memory": "32Mi"}
    image = os.environ["NCA_FIXTURE_IMAGE"]
    try:
        admin.deploy(nca.Job("pysec004-sleep", image=image, command=["sleep", "300"], **small))
        started = admin.jobs.run("pysec004-sleep")
        run_case("live a run that does not end", errors.WaitTimeoutError, lambda: admin.jobs.runs.wait(started.id, timeout="3s"), code="timeout", echoed=False, cluster=admin)
        admin.jobs.runs.cancel(started.id)
        admin.jobs.runs.wait(started.id, timeout="2m")
    except Exception as problem:  # noqa: BLE001
        fail("live extras", f"the run that does not end could not be set up: {type(problem).__name__}")
    finally:
        with contextlib.suppress(Exception):
            admin.jobs.remove("pysec004-sleep")
    try:
        crash = admin.deploy(nca.App("pysec004-crash", image=image, command=["sh", "-c", "exit 1"], **small))
        run_case("live a rollout that does not get ready", errors.DeploymentError, lambda: crash.wait_ready(timeout="20s"), code="deployment", echoed=False, cluster=admin)
    except Exception as problem:  # noqa: BLE001
        fail("live extras", f"the rollout that does not get ready could not be set up: {type(problem).__name__}")
    finally:
        with contextlib.suppress(Exception):
            admin.apps.remove("pysec004-crash", disconnect=True)

    def old_cursor():
        watch = admin.watch(cursor=1)
        RETURNED.append(watch)
        try:
            return next(iter(watch))
        finally:
            watch.close()
    run_case("live a watch from cursor 1", ANY, old_cursor, echoed=False, cluster=admin)
    classes = collections.Counter(type(exc).__name__ for _, exc in KEPT)
    say(" classes raised (exact) by the suite and these calls: " + ", ".join(f"{k} {v}" for k, v in sorted(classes.items())))
    judge_final("live final", final_scan("live"))
    # the daemons' own journals since the start of this part (an extra: the daemon is not the SDK)
    journal = collections.Counter()
    for machine in ("m1", "m2", "m3", "m4"):
        text = livemod.mx(machine, "journalctl", "-u", "nca", "--no-pager", "-o", "cat", "--since", f"@{started_at}", check=False)
        journal["bytes"] += len(text)
        journal["lines"] += text.count("\n")
        for vid, form, n in NEEDLES.find(text):
            journal[f"hits {LABELS[vid]} {form}"] += n
    say(" journals of the 4 daemons since the start: " + ", ".join(f"{k} {v}" for k, v in sorted(journal.items())))
    expect(not any(k.startswith("hits") for k in journal), "extra", "the daemons' journals hold a secret")
    (OUT / "live-classes.txt").write_text("\n".join(f"{k} {v}" for k, v in sorted(classes.items())) + "\n")


# ---------------------------------------------------------------------------------------------------- main
def main() -> int:
    global OUT, LOG, CAP
    parser = argparse.ArgumentParser()
    parser.add_argument("--part", default="proof,scripted")
    parser.add_argument("--out", required=True)
    parser.add_argument("--tag", default="")
    args = parser.parse_args()
    OUT = Path(args.out)
    OUT.mkdir(parents=True, exist_ok=True)
    LOG = open(OUT / "run.log", "w", encoding="utf-8")
    parts = args.part.split(",")
    say(f"PYSEC-004 {args.tag}; SDK {SDK_DIR}; python {sys.version.split()[0]}; uptime {' '.join(os.popen('uptime').read().split()[-5:])}")
    if "proof" in parts:
        proof()
    # the capture of logging, warnings, stdout and stderr: root logger at level 0, every logger of the package at DEBUG
    CAP = scan.Capture()
    CAP.out = TeeOut()
    CAP.start()
    logging.getLogger(PACKAGE).setLevel(logging.DEBUG)
    for name in list(logging.root.manager.loggerDict):
        if name == PACKAGE or name.startswith(PACKAGE + "."):
            logging.getLogger(name).setLevel(logging.DEBUG)
    try:
        if "scripted" in parts:
            scripted()
        if "live" in parts:
            live()
    finally:
        CAP.stop()
    # the assets of this run, before they are committed
    for line in INFO:
        say(" note: " + line)
    write_tables()
    files, size, bad = scan.scan_files(NEEDLES, sorted(p for p in OUT.rglob("*") if p.is_file()))
    say(f"files scanned {files}, bytes {size}, files with a needle {len(bad)} {[Path(b).name for b in bad]}; lines withheld by the guard {GUARD.blocked}")
    expect(not bad and GUARD.blocked == 0, "assets", f"{len(bad)} file(s) hold a needle, {GUARD.blocked} line(s) withheld")
    say("")
    if FAILURES:
        say(f"FAILED: {len(FAILURES)} expectation(s) not met")
        return 1
    say("all expectations met")
    return 0


def write_tables() -> None:
    with open(OUT / "cases.tsv", "w", encoding="utf-8") as f:
        f.write("case\twanted\tgot\tcode\tstatus\techo_carried_needle\tmask_marker\toccurrences\n")
        for row in CASE_ROWS:
            f.write("\t".join(str(x).replace("\t", " ").replace("\n", " ") for x in row) + "\n")
    with open(OUT / "hits.tsv", "w", encoding="utf-8") as f:
        f.write("case\tgroup\tbucket\tvalue\tform\tplace\tkind\tcount\n")
        for row in ROWS:
            f.write("\t".join(str(x).replace("\t", " ").replace("\n", " ") for x in row) + "\n")
    summary = collections.Counter()
    for _case, group, bucket, label, form, _place, _kind, count in ROWS:
        if bucket != "caller-frame":
            summary[(group, bucket, label, form)] += count
    with open(OUT / "final.tsv", "w", encoding="utf-8") as f:
        f.write("group\tbucket\tvalue\tform\toccurrences\n")
        for (group, bucket, label, form), n in sorted(summary.items()):
            f.write(f"{group}\t{bucket}\t{label}\t{form}\t{n}\n")
    gc_info = {"cases": len(CASE_ROWS), "exceptions kept": len(KEPT), "needle pieces": len(LABELS)}
    say(f"tables written: {gc_info}")


if __name__ == "__main__":
    raise SystemExit(main())
