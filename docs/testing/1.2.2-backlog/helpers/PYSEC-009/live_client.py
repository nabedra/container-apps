#!/usr/bin/env python3
"""PYSEC-009, live part: one case of the check, run inside the client container of the fixture cluster
(Python 3.11, the SDK at /sdk/src, NCA_ENDPOINT and NCA_API_KEY in the environment; ``live.sh`` of this folder starts it).

    python3 - CASE < live_client.py          CASE: base | status-first | deploy-first | list-first | watch-first | verify

The key in NCA_API_KEY is the admin key of the cluster (cases ``base`` and ``verify``) or the same key with the
``cluster_id`` of its metadata edited and the metadata re-encoded (the other cases). Nothing here prints a key.

Every request line the SDK writes to its TLS socket is recorded (``ssl.SSLSocket.send`` is wrapped; a send that starts
with an HTTP method is one request), so the number of requests that left the process is counted below the SDK.

Expectations, fixed before the first run (R is the id the daemon reports, F the id in the forged key, F != R):
  base          with the correct key: cluster.deploy(App "pysec009-base") returns a Deployment; apps.list() holds exactly
                "pysec009-base"; status() returns an id equal to the cluster id in the key's metadata. The calls write
                exactly: GET /v3/info, POST /v3/deploy, GET /v3/apps, GET /v3/cluster/status (4 request lines).
  status-first  forged key. status() raises an error whose class is exactly AuthenticationError, code "unauthenticated",
                naming R and F, with no key text in str, repr, args or traceback; the process wrote exactly 1 request
                line, GET /v3/info. Then deploy("pysec009-canary"), apps.list(), apps.get("pysec009-base"),
                machines.list(), secrets.list() and watch() each raise an error with the same class, code, status and
                message, and the number of request lines stays 1.
  deploy-first  forged key, a fresh Cluster. deploy("pysec009-canary") raises the same kind of error, 1 request line
                (GET /v3/info, no POST /v3/deploy); a second deploy raises the same error and the count stays 1.
  list-first    forged key, a fresh Cluster. apps.list() raises the same kind of error, 1 request line; a deploy after it
                raises the same error, count 1.
  watch-first   forged key, a fresh Cluster. watch() then the first event (for) raises the same kind of error, 1 request
                line; a deploy after it raises the same error, count 1.
  verify        with the correct key: apps.list() holds exactly "pysec009-base" with the same declaration as in ``base``
                (same JSON); apps.get("pysec009-canary") raises NotFoundError; status() succeeds and its id equals the id
                of the key; the process wrote exactly 4 request lines (the handshake and the 3 calls).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import ssl
import sys
import traceback

import nabedra_container_apps as nca

AuthenticationError = nca.errors.AuthenticationError
WIRE: list[str] = []
_METHODS = (b"GET ", b"POST ", b"PUT ", b"DELETE ", b"PATCH ", b"HEAD ")
_send = ssl.SSLSocket.send


def _wrapped(self, data, flags=0):
    head = bytes(memoryview(data)[:300])
    if head.startswith(_METHODS):
        WIRE.append(" ".join(head.split(b"\r\n", 1)[0].decode("ascii", "replace").split(" ")[:2]))
    return _send(self, data, flags)


ssl.SSLSocket.send = _wrapped

FAILS: list[str] = []
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
_meta = KEY.split(".")[1]
KEY_ID = json.loads(base64.urlsafe_b64decode(_meta + "=" * (-len(_meta) % 4)))["cluster_id"]


def emit(**kw):
    print(json.dumps(kw, sort_keys=True, default=str), flush=True)


def fail(where, why):
    FAILS.append(f"{where}: {why}")
    emit(FAIL=where, why=why)


def run(call):
    try:
        return call(), None
    except Exception as exc:  # noqa: BLE001
        return None, exc


def leak(exc):
    return "\n".join([str(exc), repr(exc), repr(exc.args), "".join(traceback.format_exception(exc))])


def sig(exc):
    return (type(exc).__name__, exc.code, exc.status, exc.message)


def check_refusal(step, exc, first=None):
    if exc is None:
        fail(step, "no error was raised")
        return
    if type(exc) is not AuthenticationError:
        fail(step, f"class is {type(exc).__module__}.{type(exc).__qualname__}: {exc}")
    if exc.code != "unauthenticated":
        fail(step, f"code {exc.code!r}")
    if first is None:
        text = str(exc)
        if KEY_ID not in text:
            fail(step, "the message does not name the key's id")
        real = os.environ.get("NCA_REAL_CLUSTER_ID")
        if real and real not in text:
            fail(step, "the message does not name the id the daemon reports")
        if text.count("'") < 4 or len([w for w in text.split("'") if len(w) == 36]) < 2:
            fail(step, f"the message does not name two ids: {text}")
    elif sig(exc) != sig(first):
        fail(step, f"a different error: {sig(exc)} vs {sig(first)}")
    if KEY in leak(exc) or KEY.split(".")[2] in leak(exc) or KEY.split(".")[1] in leak(exc):
        fail(step, "a part of the key appears in the error")


def app(name):
    return nca.App(name, image=IMAGE, command=["sleep", "3600"], port=None)


def step(name, call, expect_refusal, first=None, wire_after=None):
    result, exc = run(call)
    if expect_refusal:
        check_refusal(name, exc, first)
        if result is not None:
            fail(name, f"returned {type(result).__name__}")
    elif exc is not None:
        fail(name, f"raised {type(exc).__name__}: {exc}")
    if wire_after is not None and len(WIRE) != wire_after:
        fail(name, f"{len(WIRE)} request line(s) written, expected {wire_after}: {WIRE}")
    emit(step=name, outcome=type(exc).__name__ if exc else "ok", message=str(exc) if exc else None, wire=list(WIRE))
    return result, exc


def watch_first(c):
    w = c.watch()
    try:
        return next(iter(w))
    finally:
        w.close()


def declaration(a):
    return json.dumps(a.to_dict(), sort_keys=True)


def main(case):
    cluster = nca.Cluster.from_env()
    emit(case=case, key_cluster_id=KEY_ID, endpoint=os.environ["NCA_ENDPOINT"], sdk=nca.__file__)
    if case == "base":
        step("deploy base", lambda: cluster.deploy(app("pysec009-base")), False, wire_after=2)
        apps, _ = step("apps.list", lambda: cluster.apps.list(), False, wire_after=3)
        ids = [a.id for a in apps or []]
        if ids != ["pysec009-base"]:
            fail("apps.list", f"holds {ids}")
        emit(listing=[declaration(a) for a in apps or []], listing_sha256=hashlib.sha256("".join(declaration(a) for a in apps or []).encode()).hexdigest())
        st, _ = step("status", lambda: cluster.status(), False, wire_after=4)
        if st is not None:
            emit(reported_cluster_id=st.id, revision=st.revision, voters=len(st.voter_ids), machines=st.machine_count)
            if st.id != KEY_ID:
                fail("status", "the id the daemon reports differs from the key's")
    elif case == "verify":
        apps, _ = step("apps.list", lambda: cluster.apps.list(), False, wire_after=2)
        ids = [a.id for a in apps or []]
        if ids != ["pysec009-base"]:
            fail("apps.list", f"holds {ids}")
        emit(listing=[declaration(a) for a in apps or []], listing_sha256=hashlib.sha256("".join(declaration(a) for a in apps or []).encode()).hexdigest())
        result, exc = run(lambda: cluster.apps.get("pysec009-canary"))
        if type(exc) is not nca.errors.NotFoundError or result is not None:
            fail("apps.get canary", f"expected NotFoundError, got {type(exc).__name__ if exc else 'a result'}")
        emit(step="apps.get canary", outcome=type(exc).__name__ if exc else "ok", message=str(exc) if exc else None, wire=list(WIRE))
        if len(WIRE) != 3:
            fail("apps.get canary", f"{len(WIRE)} request lines so far, expected 3: {WIRE}")
        st, _ = step("status", lambda: cluster.status(), False, wire_after=4)
        if st is not None:
            emit(reported_cluster_id=st.id, revision=st.revision, voters=len(st.voter_ids), machines=st.machine_count)
            if st.id != KEY_ID:
                fail("status", "the id the daemon reports differs from the key's")
    else:
        first_call = {
            "status-first": lambda: cluster.status(),
            "deploy-first": lambda: cluster.deploy(app("pysec009-canary")),
            "list-first": lambda: cluster.apps.list(),
            "watch-first": lambda: watch_first(cluster),
        }[case]
        _, first = step(f"{case}: first call", first_call, True, wire_after=1)
        if WIRE != ["GET /v3/info"]:
            fail(case, f"the one request line is {WIRE}")
        later = [("deploy canary", lambda: cluster.deploy(app("pysec009-canary")))]
        if case == "status-first":
            later += [
                ("apps.list", lambda: cluster.apps.list()),
                ("apps.get", lambda: cluster.apps.get("pysec009-base")),
                ("machines.list", lambda: cluster.machines.list()),
                ("secrets.list", lambda: cluster.secrets.list()),
                ("watch first event", lambda: watch_first(cluster)),
            ]
        elif case == "deploy-first":
            later = [("second deploy canary", lambda: cluster.deploy(app("pysec009-canary")))]
        for name, call in later:
            step(f"{case}: later {name}", call, True, first=first, wire_after=1)
    cluster.close()
    emit(case=case, requests_written=len(WIRE), failures=len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
