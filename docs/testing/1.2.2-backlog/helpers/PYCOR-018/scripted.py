#!/usr/bin/env python3
"""PYCOR-018, scripted part: the bodies of ``apps.stop``, ``apps.start``, ``apps.restart`` and ``apps.metrics_push``.

    python3 scripted.py [--out DIR] [--rounds 10]

SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone. The endpoint is helpers/shared/endpoint.py (a
local HTTPS server with a test CA that answers from a script and logs every request with its exact body).

Setup. One app, ``scripted-app``, declared with an image, an env, a scale and a command whose values are easy to find:
image ``registry.example.com/secret-image:9``, env ``MARK=marker-value-77``, ``scale=4``, ``command=["sleep","3600"]``,
``reserved_cpu=0.5``. The endpoint answers ``GET /v3/apps/scripted-app`` with that declaration (version 3), so the
client has read the spec before each operation (the "spec read earlier" of the record). It answers each operation
``POST`` (``:stop``, ``:start``, ``:restart``, ``/metrics``) with a success, and the restart with a Deployment whose
``action`` is ``restarted``. ``POST /v3/deploy`` is scripted too, so that a client that wrote the spec would be seen
writing it rather than failing on a 404.

Expectations, fixed before the run (R = rounds, default 10; every one is required unless it says "recorded"):
  E1  For each of the R rounds and each operation, the requests logged between the call's start and its return,
      leaving out ``GET /v3/info`` (the handshake of a new connection), are exactly one.
  E2  That request is a ``POST`` to exactly ``/v3/apps/scripted-app:stop`` / ``:start`` / ``:restart`` /
      ``/v3/apps/scripted-app/metrics``, with an empty query.
  E3  The body of stop, start and restart parses as JSON and equals ``{}``. The body of a push is an object whose keys
      are exactly ``name``, ``value``, ``pod_id`` and ``timestamp`` (the last two ``null`` when not given), with the
      values that were given (``value`` as a number, ``timestamp`` as integer milliseconds).
  E4  No key at any depth of any body is a key of the declaration (every key at any depth of the declaration's wire JSON,
      plus ``pod_spec``, ``spec``, ``env``, ``image``, ``scale``, ``declaration`` and ``resources``), apart from the
      push's own four keys.
  E5  The raw bytes of every body contain none of ``secret-image``, ``marker-value-77`` and ``sleep``.
  E6  Over the whole log there is no request to ``/v3/deploy`` and no ``PUT``/``PATCH`` to ``/v3/apps...``.
  E7  The ``restart`` answer is a ``Deployment`` with ``action == "restarted"``, ``app_id == "scripted-app"`` and no
      ``changes``.
  Recorded, not required: the headers of each operation (``If-Match`` present or not, ``Idempotency-Key`` present).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, ok, use_sdk  # noqa: E402

nca = use_sdk()

APP = "scripted-app"
IMAGE = "registry.example.com/secret-image:9"
MARK = "marker-value-77"
SECRET_BYTES = (b"secret-image", MARK.encode(), b"sleep")
EXTRA_FORBIDDEN = {"pod_spec", "spec", "env", "image", "scale", "declaration", "resources"}
PUSH_KEYS = {"name", "value", "pod_id", "timestamp"}


def keys_at_any_depth(value, out=None):
    out = set() if out is None else out
    if isinstance(value, dict):
        for k, v in value.items():
            out.add(k)
            keys_at_any_depth(v, out)
    elif isinstance(value, list):
        for v in value:
            keys_at_any_depth(v, out)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    ap.add_argument("--rounds", type=int, default=10)
    args = ap.parse_args()
    out = Path(args.out) if args.out else None
    if out:
        out.mkdir(parents=True, exist_ok=True)

    app = nca.App(APP, image=IMAGE, port=None, scale=4, reserved_cpu=0.5, env={"MARK": MARK},
                  command=["sleep", "3600"])
    wire = app.to_dict()
    forbidden = (keys_at_any_depth(wire) | EXTRA_FORBIDDEN) - PUSH_KEYS
    checks: list[dict] = []
    rows: list[dict] = []

    def check(name, good, **data):
        checks.append({"check": name, "ok": bool(good), **data})

    deployment = {"id": "dep-scripted-1", "kind": "app", "resource_id": APP, "app_id": APP, "revision": 7,
                  "action": "restarted", "changes": []}
    with Endpoint() as ep:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key, timeout="10s")
        ep.on("GET", f"/v3/apps/{APP}", ok({**wire, "version": 3}))
        for suffix in (":stop", ":start"):
            ep.on("POST", f"/v3/apps/{APP}{suffix}", ok({}))
        ep.on("POST", f"/v3/apps/{APP}:restart", ok(deployment))
        ep.on("POST", f"/v3/apps/{APP}/metrics", ok({}))
        ep.on("POST", "/v3/deploy", ok({**deployment, "action": "updated", "changes": []}))

        pushes = [dict(), dict(pod_id="pod-main-1"),
                  dict(timestamp=datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)),
                  dict(pod_id="pod-main-2", timestamp=datetime(2026, 12, 16, 12, 0, 5, tzinfo=timezone.utc))]
        for rnd in range(args.rounds):
            ops = [("stop", lambda: cluster.apps.stop(APP), f"/v3/apps/{APP}:stop"),
                   ("start", lambda: cluster.apps.start(APP), f"/v3/apps/{APP}:start"),
                   ("restart", lambda: cluster.apps.restart(APP), f"/v3/apps/{APP}:restart")]
            push_kw = pushes[rnd % len(pushes)]
            ops.append(("metrics_push", lambda kw=push_kw: cluster.apps.metrics_push(APP, "queue_depth", 3.5 + rnd, **kw),
                        f"/v3/apps/{APP}/metrics"))
            for name, call, path in ops:
                cluster.apps.get(APP)  # the client holds the declaration it read earlier
                mark = len(ep.log)
                result = call()
                window = [r for r in ep.log[mark:] if not (r.method == "GET" and r.path == "/v3/info")]
                tag = f"round {rnd + 1} {name}"
                check(f"E1 one request: {tag}", len(window) == 1, n=len(window),
                      requests=[f"{r.method} {r.path}" for r in window])
                if len(window) != 1:
                    continue
                r = window[0]
                check(f"E2 method, path, no query: {tag}", r.method == "POST" and r.path == path and r.query == "",
                      method=r.method, path=r.path, query=r.query)
                try:
                    body = json.loads(r.body.decode("utf-8")) if r.body else None
                except ValueError:
                    body = "<not json>"
                if name == "metrics_push":
                    expected = {"name": "queue_depth", "value": 3.5 + rnd,
                                "pod_id": push_kw.get("pod_id"),
                                "timestamp": (int(push_kw["timestamp"].timestamp() * 1000)
                                              if "timestamp" in push_kw else None)}
                    check(f"E3 body is the operation: {tag}", body == expected, body=body, expected=expected)
                else:
                    check(f"E3 body is {{}}: {tag}", body == {}, body=body)
                found = keys_at_any_depth(body) & forbidden
                check(f"E4 no declaration key: {tag}", not found, found=sorted(found))
                leaked = [s.decode() for s in SECRET_BYTES if s in r.body]
                check(f"E5 no declaration value in the bytes: {tag}", not leaked, leaked=leaked)
                if name == "restart":
                    check(f"E7 restart answer: {tag}",
                          type(result).__name__ == "Deployment" and result.action == "restarted"
                          and result.app_id == APP and not result.changes,
                          action=getattr(result, "action", None), app_id=getattr(result, "app_id", None))
                rows.append({"round": rnd + 1, "op": name, "method": r.method, "target": r.target,
                             "body": r.body.decode("utf-8", "replace"),
                             "if_match": r.header("If-Match") is not None,
                             "idempotency_key": r.header("Idempotency-Key") is not None,
                             "content_length": r.header("Content-Length")})
        bad = [f"{r.method} {r.path}" for r in ep.log
               if r.path == "/v3/deploy" or (r.method in ("PUT", "PATCH") and r.path.startswith("/v3/apps"))]
        check("E6 no declaration write in the whole log", not bad, found=bad, total_requests=len(ep.log))
        log = [{"method": r.method, "target": r.target,
                "headers": [(k, "<redacted>" if k.lower() == "authorization" else v) for k, v in r.headers],
                "body": r.body.decode("utf-8", "replace")} for r in ep.log]
        cluster.close()

    failed = [c for c in checks if not c["ok"]]
    summary = {"sdk_src": os.environ.get("NCA_SDK_SRC") or "sdk/python/src (this clone)", "rounds": args.rounds,
               "checks": len(checks), "failed": len(failed), "forbidden_keys": sorted(forbidden),
               "time": time.strftime("%Y-%m-%d %H:%M:%S"), "load": open("/proc/loadavg").read().strip()}
    names = sorted({c["check"].split(":")[0] for c in checks})
    print(json.dumps(summary, indent=1))
    for n in names:
        group = [c for c in checks if c["check"].split(":")[0] == n]
        print(f"{n}: {sum(c['ok'] for c in group)}/{len(group)} ok")
    for c in failed[:12]:
        print("FAIL", json.dumps(c, default=str)[:400])
    if out:
        (out / "summary.json").write_text(json.dumps({**summary, "checks_detail": checks}, indent=1, default=str))
        with (out / "operations.jsonl").open("w") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")
        with (out / "request-log.jsonl").open("w") as f:
            for row in log:
                f.write(json.dumps(row) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
