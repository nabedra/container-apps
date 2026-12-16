#!/usr/bin/env python3
"""PYCMP-001: SDK and daemon API versions must match (Python SDK 1.2.2, admin API v3).

    python3 check.py [--out DIR]

SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone. Endpoint: shared/endpoint.py.
The mapping of the record's 7 cases to the 1.2.2 contract, and every expectation below, are written in
evidence/PYCMP-001.md ("Mapping" and "Expectations") and were committed before the first run.

Cases (SDK 1.2.2 implements admin API 3; its major version is 1). Each is one fresh endpoint and one fresh Cluster.
  S1  daemon 1.2.2, api_version 3       first call succeeds
  S2  daemon 1.2.7, api_version 3       first call succeeds (patch differs)
  S3  daemon 1.4.0, api_version 3       first call succeeds (minor differs)
  F4  a 1.0.0 daemon: every /v1 route 410 incompatible_api, /v2 404, /v3 404          UnavailableError
  F5  daemon 0.9.0, api_version 2       UnavailableError
  F6  daemon 2.0.0, api_version 4       UnavailableError
  F7  daemon 3.1.0, api_version 5       UnavailableError
Reading probes (not among the 7; they separate what the SDK compares):
  P1  daemon 2.0.0, api_version 3       P2  daemon 0.9.0, api_version 3       P3  daemon 1.2.2, api_version 4
Later 410 (a daemon that answers 410 incompatible_api): L0 on the handshake, L1 on a read, L2 on a write, L3 on a stream.
  L2b, L2c: a write whose secret value is "b" / "api" (substrings of "incompatible_api") answered 410 incompatible_api by a
  daemon whose text quotes the value; the code must reach the SDK's decision unmangled and the message must be masked.
Second attempt (SDK with the fix of the incompatible_api texts): the judgement of "names the version to use" is the rule of
release_to_run() below (no dependence on the word "use"); see evidence/PYCMP-001.md, "Second attempt: judgement fixed before the run".

Exit code 0 when every expectation holds, 1 otherwise. Nothing here writes or prints the API key.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import CLUSTER_ID, Endpoint, error, ok, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors
SDK_VERSION = nca.__version__
RESULTS: list[tuple] = []   # (case, sentence, ok, detail)
ROWS: list[dict] = []       # every request, one row (no Authorization value)
SUMMARY: list[dict] = []    # one row per case
STATUS = {"id": CLUSTER_ID, "name": "t", "revision": 1, "leader_id": None, "voter_ids": [], "quorum_available": True,
          "machine_count": 0, "app_count": 0, "pod_count": 0}
# The ordinary write cases use a value that is no part of any error text. The accidental case of the first attempt
# ("b" masked the code) is brought back on purpose as L2b and L2c.
SECRET_VALUE = "pycmp001-scripted-value"
DAEMON_410 ="this daemon serves admin API version 3; the request asked for another version"  # daemon/src/api/v2/mod.rs


def check(case, sentence, good, detail=""):
    RESULTS.append((case, sentence, bool(good), detail))
    print(f"{'ok  ' if good else 'FAIL'} {case} {sentence}{(': ' + detail) if detail else ''}", flush=True)


def attempt(fn):
    try:
        return fn(), None
    except Exception as exc:  # noqa: BLE001
        return None, exc


def paths(ep, start=0):
    return [f"{r.method} {r.path}" for r in ep.log[start:]]


def dump(case, ep):
    for i, r in enumerate(ep.log):
        ROWS.append({"case": case, "n": i, "method": r.method, "target": r.target, "conn": r.conn,
                     "x-nca-api-version": r.header("X-NCA-API-Version"), "user-agent": r.header("User-Agent"),
                     "authorization": "present" if r.header("Authorization") else "absent",
                     "idempotency-key": "present" if r.header("Idempotency-Key") else "absent"})


VERBS = r"(?:run|use|install|upgrade|downgrade|update|pin|switch|deploy)"


def whole(version, msg):
    """The version string as a whole token (1.2.2 is not found inside 1.2.20 or 11.2.2)."""
    return re.search(r"(?<![\d.])" + re.escape(version) + r"(?![\d])(?!\.\d)", msg) is not None


def release_to_run(msg):
    """At least one release (line) number, X.Y or X.Y.Z, is given as what to run or install: it stands in a clause that
    begins with an instruction verb (run, use, install, upgrade, downgrade, update, pin, switch, deploy), in the same
    sentence (no full stop between the verb and the number). Endpoint URLs and IP literals are removed first."""
    text = re.sub(r"https?://\S+", "", msg)
    return re.search(r"\b" + VERBS + r"\b[^.]*?(?<![\d.])v?\d+\.\d+(?:\.\d+)?(?![\d])", text, re.I) is not None


def same(a, b):
    return a is not None and b is not None and type(a) is type(b) and (a.code, str(a)) == (b.code, str(b))


def old_daemon(ep):
    ep.on("*", "/v1/*", error(410, "incompatible_api",
          "admin API v1 was removed in nca 1.1.0; use a client for API v2 (nabedra-container-apps >= 1.1.0)"))
    ep.on("*", "/v2/*", error(404, "not_found"))
    ep.on("GET", "/v3/info", error(404, "not_found"))


def refusal(case, exc, daemon_version, answered):
    """The shape of the raised error: exact class, code, and what the message names."""
    check(case, "raises exactly UnavailableError", exc is not None and type(exc) is errors.UnavailableError,
          type(exc).__name__ if exc is not None else "no exception: the call proceeded")
    if exc is None:
        return
    check(case, "code is incompatible_api", getattr(exc, "code", None) == "incompatible_api", repr(getattr(exc, "code", None)))
    msg = str(exc)
    check(case, "message names the SDK version", whole(SDK_VERSION, msg), f"sdk {SDK_VERSION}")
    if answered:
        check(case, "message names the daemon version", whole(daemon_version, msg), f"daemon {daemon_version}")
    check(case, "message names a release (line) to run or install", release_to_run(msg), "an instruction verb, then X.Y or X.Y.Z, in one sentence")


def after_refusal(case, ep, exc1, cluster, first_end):
    """Nothing is sent after the compatibility read, and later calls raise the same error."""
    check(case, "no request after the first call but the compatibility read", paths(ep) == ["GET /v3/info"], " ".join(paths(ep)))
    exc2 = attempt(cluster.status)[1]
    check(case, "second call raises the same error", same(exc1, exc2),
          f"{type(exc2).__name__ if exc2 else None} {getattr(exc2, 'code', None)}")
    others = {"apps.list": lambda: cluster.apps.list(), "machines.list": lambda: cluster.machines.list(),
              "secrets.set": lambda: cluster.secrets.set("a", SECRET_VALUE), "watch": lambda: next(iter(cluster.watch(cursor=0)))}
    for name, fn in others.items():
        e = attempt(fn)[1]
        check(case, f"later call {name} raises the same error", same(exc1, e), f"{type(e).__name__ if e else None} {getattr(e, 'code', None)}")
    check(case, "no request at all after the first call (second call and four later calls)", len(ep.log) == first_end,
          f"{len(ep.log)} requests in total, {first_end} after the first call")
    check(case, "no request names another API version or touches /v1, /v2 or machines",
          all(r.header("X-NCA-API-Version") == "3" and r.path.startswith("/v3/") and not r.path.startswith("/v3/machines")
              for r in ep.log), " ".join(paths(ep)))


def run_ok(case, daemon_version, api_version):
    with Endpoint(daemon_version=daemon_version) as ep:
        ep.on("GET", "/v3/info", ok({"cluster_id": ep.cluster_id, "daemon_version": daemon_version, "api_version": api_version}))
        ep.on("GET", "/v3/cluster/status", ok(STATUS))
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        try:
            got, exc = attempt(cluster.status)
            check(case, "first call succeeds", exc is None and got is not None and got.revision == 1, repr(exc))
            check(case, "requests are exactly GET /v3/info then GET /v3/cluster/status", paths(ep) == ["GET /v3/info", "GET /v3/cluster/status"], " ".join(paths(ep)))
            check(case, "every request names X-NCA-API-Version 3 and carries a bearer",
                  all(r.header("X-NCA-API-Version") == "3" and (r.header("Authorization") or "").startswith("Bearer ") for r in ep.log))
            check(case, "the version the SDK learned is the one reported",
                  (cluster._transport.server_info or {}).get("daemon_version") == daemon_version, str((cluster._transport.server_info or {}).get("daemon_version")))
            n = len(ep.log)
            attempt(cluster.status)
            check(case, "a second call is one request (the handshake is not repeated)", len(ep.log) == n + 1, f"{len(ep.log) - n}")
            SUMMARY.append({"case": case, "daemon": daemon_version, "api": api_version, "result": "success", "message": ""})
        finally:
            dump(case, ep)
            cluster.close()


def run_refused(case, daemon_version, api_version, old=False, answered=True, expect_refusal=True):
    with Endpoint(daemon_version=daemon_version or "1.0.0") as ep:
        if old:
            old_daemon(ep)
        else:
            ep.on("GET", "/v3/info", ok({"cluster_id": ep.cluster_id, "daemon_version": daemon_version, "api_version": api_version}))
        ep.on("GET", "/v3/cluster/status", ok(STATUS))
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        try:
            got, exc1 = attempt(cluster.status)
            first_end = len(ep.log)
            refusal(case, exc1, daemon_version, answered)
            SUMMARY.append({"case": case, "daemon": daemon_version, "api": api_version,
                            "result": type(exc1).__name__ if exc1 else "proceeded", "code": getattr(exc1, "code", None),
                            "message": str(exc1) if exc1 else ""})
            if exc1 is not None:
                after_refusal(case, ep, exc1, cluster, first_end)
            else:
                check(case, "no request after the first call but the compatibility read", False, " ".join(paths(ep)))
        finally:
            dump(case, ep)
            cluster.close()


def run_later(case, kind, value=SECRET_VALUE, quote=False):
    """quote: the daemon's text and request id quote the secret value `value` (a careless daemon)."""
    daemon_text = DAEMON_410 + (f' The rejected value was "{value}".' if quote else "")
    rid = f"rq-{value}-z" if quote else None
    with Endpoint() as ep:
        if kind == "handshake":
            ep.on("GET", "/v3/info", error(410, "incompatible_api", daemon_text))
        ep.on("GET", "/v3/cluster/status", ok(STATUS))
        ep.on("GET", "/v3/apps", error(410, "incompatible_api", daemon_text))
        ep.on("PUT", "/v3/secrets/*", error(410, "incompatible_api", daemon_text, request_id=rid))
        ep.on("GET", "/v3/events", error(410, "incompatible_api", daemon_text))
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        try:
            if kind == "handshake":
                got, exc1 = attempt(cluster.status)
            else:
                got, exc0 = attempt(cluster.status)
                check(case, "the call before the 410 succeeds", exc0 is None and got is not None, repr(exc0))
                call = {"read": lambda: cluster.apps.list(), "write": lambda: cluster.secrets.set("a", value),
                        "stream": lambda: next(iter(cluster.watch(cursor=0)))}[kind]
                got, exc1 = attempt(call)
            first_end = len(ep.log)
            refusal(case, exc1, "1.2.2", kind != "handshake")  # a daemon that answered /v3/info reported 1.2.2
            target = {"handshake": "/v3/info", "read": "/v3/apps", "write": "/v3/secrets/a", "stream": "/v3/events"}[kind]
            n_410 = sum(1 for r in ep.log if r.path == target)
            check(case, "the 410 call is one request (not retried)", n_410 == 1, f"{n_410}")
            SUMMARY.append({"case": case, "daemon": "answers 410", "api": "", "result": type(exc1).__name__ if exc1 else "proceeded",
                            "code": getattr(exc1, "code", None), "message": str(exc1) if exc1 else ""})
            if exc1 is not None:
                e2 = attempt(cluster.status)[1]
                check(case, "the next call raises the same error", same(exc1, e2), f"{type(e2).__name__ if e2 else None}")
                e3 = attempt(lambda: cluster.apps.list())[1]
                check(case, "and the one after it", same(exc1, e3))
                check(case, "no request after the 410", len(ep.log) == first_end, f"{len(ep.log) - first_end} more")
                if quote:
                    sent = [r for r in ep.log if r.path == "/v3/secrets/a"]
                    check(case, "the write was sent with the secret value in its body", len(sent) == 1 and value.encode() in sent[0].body,
                          f"{len(sent)} write request(s)")
                    e4 = attempt(lambda: cluster.secrets.set("a", value))[1]
                    check(case, "a second write raises the same error and sends 0 requests", same(exc1, e4) and len(ep.log) == first_end,
                          f"{len(ep.log) - first_end} more")
                    fields = {"str": str(exc1), "repr": repr(exc1), "args": repr(exc1.args), "message": str(getattr(exc1, "message", "")),
                              "path": str(getattr(exc1, "path", "")), "request_id": str(getattr(exc1, "request_id", ""))}
                    quoted = f'value was "{value}"'
                    leaks = [k for k, v in fields.items() if quoted in v or (rid and rid in v)]
                    check(case, "the daemon's quote of the secret value is hidden (str, repr, args, message, path, request_id)", not leaks,
                          f"leaking fields: {leaks}")
                    check(case, "the masked message shows the mask", "***" in str(exc1), "masked text present")
        finally:
            dump(case, ep)
            cluster.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=None)
    parser.add_argument("--only", default=None, help="comma-separated case ids (default: all)")
    args = parser.parse_args()
    only = set(args.only.split(",")) if args.only else None
    print(f"sdk {SDK_VERSION} from {nca.__file__}", flush=True)
    plan = [("S1", run_ok, ("1.2.2", 3), {}), ("S2", run_ok, ("1.2.7", 3), {}), ("S3", run_ok, ("1.4.0", 3), {}),
            ("F4", run_refused, (None, None), {"old": True, "answered": False}),
            ("F5", run_refused, ("0.9.0", 2), {}), ("F6", run_refused, ("2.0.0", 4), {}), ("F7", run_refused, ("3.1.0", 5), {}),
            ("P1", run_refused, ("2.0.0", 3), {}), ("P2", run_refused, ("0.9.0", 3), {}), ("P3", run_refused, ("1.2.2", 4), {}),
            ("L0", run_later, ("handshake",), {}), ("L1", run_later, ("read",), {}), ("L2", run_later, ("write",), {}),
            ("L3", run_later, ("stream",), {}),
            ("L2b", run_later, ("write",), {"value": "b", "quote": True}),
            ("L2c", run_later, ("write",), {"value": "api", "quote": True})]
    for case, fn, params, kwargs in plan:
        if only is None or case in only:
            fn(case, *params, **kwargs)
    bad = [r for r in RESULTS if not r[2]]
    print(f"{len(RESULTS)} expectations, {len(bad)} failing")
    for case, sentence, _, detail in bad:
        print(f"  FAILED {case}: {sentence} {detail}")
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "results.tsv").write_text("case\texpectation\tresult\tdetail\n" + "".join(
            f"{c}\t{s}\t{'ok' if g else 'FAIL'}\t{d}\n" for c, s, g, d in RESULTS), encoding="utf-8")
        (out / "requests.jsonl").write_text("".join(json.dumps(r) + "\n" for r in ROWS), encoding="utf-8")
        (out / "cases.json").write_text(json.dumps(SUMMARY, indent=1) + "\n", encoding="utf-8")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
