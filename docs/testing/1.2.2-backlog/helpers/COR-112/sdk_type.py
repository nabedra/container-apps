#!/usr/bin/env python3
"""COR-112: `cluster.webhooks.test(id)` returns a `CheckResult` and sends one `POST /v3/webhooks/{id}:test` (scripted endpoint, no cluster).

    python3 sdk_type.py            exit 0 when the type, the fields and the single request are as expected
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from endpoint import Endpoint, ok, use_sdk  # noqa: E402

nca = use_sdk()
with Endpoint(names=["cluster.example.com"]) as ep:
    cluster = nca.Cluster(ep.url, api_key=ep.api_key)
    ep.on("POST", "/v3/webhooks/hook-a:test", ok({"ok": True, "message": "receiver answered 200"}),
          ok({"ok": False, "message": "receiver answered 503"}))
    first = cluster.webhooks.test("hook-a")
    second = cluster.webhooks.test("hook-a")
    posts = [r for r in ep.log if r.method == "POST"]
    print(type(first).__module__ + "." + type(first).__name__, first, second, f"{len(posts)} POST requests", posts[0].target)
    good = (type(first).__name__ == "CheckResult" and first.ok is True and first.message == "receiver answered 200"
            and second.ok is False and second.message == "receiver answered 503"
            and len(posts) == 2 and posts[0].target == "/v3/webhooks/hook-a:test")
    sys.exit(0 if good else 1)
