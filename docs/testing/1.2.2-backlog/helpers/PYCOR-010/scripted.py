#!/usr/bin/env python3
"""PYCOR-010, scripted part: deploy returns the committed deployment (Python SDK 1.2.2).

    python3 scripted.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

The expectations come from the record and from the 1.2.2 documents, not from the SDK source. The record says
``apps.deploy(app, refresh_images=False, expected_revision=None)`` and
``cluster.deploy(*apps, refresh_images=False, expected_revision=None)``. 1.2 has ``cluster.deploy(*resources,
refresh_images=False, dry_run=False, adopt=None)`` (``POST /v3/deploy``) and no ``expected_revision`` (see the
evidence note for the sentences that changed). What this check tests, on a scripted HTTPS endpoint (shared/endpoint.py)
that answers from a script and logs every request:

  S1  the 4 combinations of refresh_images (False, True) and a version condition (none, ``if_version=``): the
      query holds no ``refresh_images`` (nor anything else), no ``If-Match`` header is sent, the envelope carries
      ``refresh_images`` as the flag, and the body holds only the envelope fields. The two combinations with a
      condition are refused by the call (``TypeError``, 0 requests): ``expected_revision=`` and ``if_version=``
      are not parameters of ``cluster.deploy`` in 1.2.
  S2  a batch of 3 apps is 1 write request with 3 documents, ``kind`` ``app``, ``spec`` equal to ``to_dict()``
      (a mixed App, Job, Webhook, PriceSheet batch likewise).
  S3  no apps, and the same app id twice, raise ValidationError with 0 requests (not even the handshake).
  S4  the answer naming revision 17 returns a Deployment numbered 17 with the answer's id, kind, resource_id,
      app_id, action and changes (created, updated, unchanged no-op, batch and app kinds); the cluster
      status route says 16 and is never asked.
  S5  the call returns when the answer arrives and never waits for pods: after the answer there is no other
      request (no poll of the deployment, no status read) even when the deployment route says rolling_out;
      an answer delayed by 1.0 s returns after 1.0 s; ``wait_ready`` is the separate call that waits.
  S6  there is no async client.

Exit 0 when all hold.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, ok, stall, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=None)
ARGS = ap.parse_args()
OUT = Path(ARGS.out) if ARGS.out else None
LOG = open(OUT / "scripted.log", "w") if OUT else None
ROWS: list[str] = []
CHECKS: list[tuple[str, bool, str]] = []


def say(text: str) -> None:
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


def check(name: str, passed: bool, detail: object = "") -> bool:
    CHECKS.append((name, bool(passed), str(detail)))
    say(f"{'ok  ' if passed else 'FAIL'} {name}" + (f"  [{detail}]" if detail != "" else ""))
    return bool(passed)


def writes(ep: Endpoint) -> list:
    """Every logged request but the SDK's own handshake."""
    return [r for r in ep.log if r.path != "/v3/info"]


def post_of(ep: Endpoint):
    """The deploy write among the logged requests (None when the SDK sent none). A request the SDK adds must
    not hide a mismatch or end the run, so the checks of the write read it from here and the request counts
    are checked apart."""
    return next((r for r in writes(ep) if r.method == "POST" and r.path == "/v3/deploy"), None)


def row(case: str, request) -> None:
    body = json.loads(request.body) if request.body else {}
    ROWS.append("\t".join([case, request.method, request.target, request.query or "-",
                           request.header("If-Match") or "-",
                           "yes" if request.header("Idempotency-Key") else "no",
                           ",".join(sorted(body)) if isinstance(body, dict) else "-",
                           str(body.get("refresh_images", "-")) if isinstance(body, dict) else "-"]))


def app(i: int, **kw):
    base = dict(image="nginx", port=8080 + i, env={"MODE": f"m{i}", "K": "v"}, labels={"tier": f"t{i}"},
                health="/", reserved_cpu=0.25 * (i + 1), reserved_memory="64Mi", command=["sh", "-c", f"echo {i}"])
    base.update(kw)
    return nca.App(f"web-{i}", **base)


CHANGE = {"action": "update", "kind": "app", "resource_id": "web-0", "requires_rollout": True,
          "diff": {"env[\"MODE\"]": {"before": "sha256:5e8848a1c1f2", "after": "sha256:9b74c9897bac"}}}
CHANGE2 = {"action": "create", "kind": "app", "resource_id": "web-1", "requires_rollout": False,
           "diff": {"image": {"before": None, "after": "nginx"}}}
DEPLOYMENT = {"id": "d-1042", "kind": "batch", "resource_id": "app/web-0,app/web-1", "app_id": None, "revision": 17,
              "action": "updated", "changes": [CHANGE, CHANGE2]}
STATUS16 = {"id": "c", "name": "n", "revision": 16, "leader_id": "1", "voter_ids": ["1"], "quorum_available": True,
            "machine_count": 1, "app_count": 1, "pod_count": 1}
ROLLING = {"deployment_id": "d-1042", "revision": 17, "state": "rolling_out", "apps": [], "message": None}


def new_endpoint() -> Endpoint:
    ep = Endpoint(names=["cluster.example.com"])
    ep.start()
    ep.on("POST", "/v3/deploy", ok(DEPLOYMENT))
    ep.on("GET", "/v3/cluster/status", ok(STATUS16))
    ep.on("GET", "/v3/deployments/*", ok(ROLLING))
    return ep


def s1() -> None:
    say("== S1: the 4 combinations of refresh_images and a version condition")
    for refresh in (False, True):
        for condition in (None, "if_version", "expected_revision"):
            ep = new_endpoint()
            try:
                with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
                    a = app(0)
                    case = f"refresh={refresh} condition={condition}"
                    if condition is None:
                        d = cluster.deploy(a, refresh_images=refresh)
                        reqs = writes(ep)
                        check(f"S1 {case}: 1 request, POST /v3/deploy", len(reqs) == 1 and reqs[0].method == "POST"
                              and reqs[0].path == "/v3/deploy", [f"{r.method} {r.target}" for r in reqs])
                        r = post_of(ep)
                        if r is None:
                            check(f"S1 {case}: a POST /v3/deploy was sent", False, "none")
                            continue
                        row(case, r)
                        check(f"S1 {case}: query empty (no refresh_images flag in the query)",
                              urlsplit(r.target).query == "", r.target)
                        check(f"S1 {case}: no If-Match header", r.header("If-Match") is None, r.header("If-Match"))
                        body = r.json()
                        check(f"S1 {case}: envelope fields only",
                              sorted(body) == ["adopt", "dry_run", "refresh_images", "resources"], sorted(body))
                        check(f"S1 {case}: body refresh_images is {refresh}, dry_run false, adopt empty",
                              body["refresh_images"] is refresh and body["dry_run"] is False and body["adopt"] == [],
                              {k: body[k] for k in ("refresh_images", "dry_run", "adopt")})
                        check(f"S1 {case}: one resource, kind app, spec equals to_dict()",
                              body["resources"] == [{"kind": "app", "spec": json.loads(json.dumps(a.to_dict()))}],
                              list(body["resources"][0]))
                        check(f"S1 {case}: Idempotency-Key present (repeatable write)",
                              bool(r.header("Idempotency-Key")), "")
                        check(f"S1 {case}: a Deployment returned", type(d).__name__ == "Deployment", type(d).__name__)
                    else:
                        try:
                            cluster.deploy(a, refresh_images=refresh, **{condition: 3})
                            raised = None
                        except Exception as exc:  # noqa: BLE001
                            raised = exc
                        check(f"S1 {case}: refused by the call with TypeError, 0 requests",
                              isinstance(raised, TypeError) and len(ep.log) == 0,
                              f"{type(raised).__name__}: {raised}; requests {len(ep.log)}")
            finally:
                ep.stop()


def s2() -> None:
    say("== S2: a batch is one request with every document")
    ep = new_endpoint()
    try:
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            apps = [app(0), app(1), app(2, scale=nca.Autoscale(min=1, max=4), routes=["a.example.com"])]
            cluster.deploy(*apps)
            reqs = writes(ep)
            check("S2 batch of 3 apps: 1 request", len(reqs) == 1, [f"{r.method} {r.path}" for r in reqs])
            body = post_of(ep).json()
            row("batch of 3", post_of(ep))
            check("S2 batch of 3 apps: 3 documents, kind app, specs equal to_dict(), in the order passed",
                  body["resources"] == [{"kind": "app", "spec": json.loads(json.dumps(a.to_dict()))} for a in apps],
                  [r["spec"]["id"] for r in body["resources"]])
            check("S2 batch of 3 apps: body holds only the envelope", sorted(body) == ["adopt", "dry_run", "refresh_images", "resources"],
                  sorted(body))
            ep.clear()
            ep.on("POST", "/v3/deploy", ok(DEPLOYMENT))
            mixed = [app(0), nca.Job("nightly", image="busybox", command=["date"], schedule="0 3 * * *"),
                     nca.Webhook("hook", url="https://hooks.example.com/n", events=["app.*"], secret=nca.Secret("k")),
                     nca.PriceSheet(currency="EUR", basis="used", rules=[nca.Price(cpu_core_hour="0.04")])]
            cluster.deploy(*mixed)
            reqs = writes(ep)
            post = post_of(ep).json()
            row("mixed batch", post_of(ep))
            check("S2 mixed batch of 4 declarations: 1 request, specs equal to_dict(), kinds app/job/webhook/prices",
                  len(reqs) == 1 and [r["kind"] for r in post["resources"]] == ["app", "job", "webhook", "prices"]
                  and [r["spec"] for r in post["resources"]] == [json.loads(json.dumps(m.to_dict())) for m in mixed],
                  [f"{r.method} {r.path}" for r in reqs])
    finally:
        ep.stop()


def s3() -> None:
    say("== S3: no apps and a repeated id raise ValidationError before any request")
    a = app(0)
    cases = {
        "no resources": [],
        "the same app twice": [a, a],
        "two apps with the same id": [app(0), app(0, port=9999)],
        "same id on the third of 3": [app(1), app(2), app(1)],
        "same id after a refresh flag": [a, a],
    }
    for name, args in cases.items():
        ep = new_endpoint()
        try:
            with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
                kw = {"refresh_images": True} if "refresh" in name else {}
                try:
                    cluster.deploy(*args, **kw)
                    raised = None
                except Exception as exc:  # noqa: BLE001
                    raised = exc
                check(f"S3 {name}: ValidationError, 0 requests",
                      isinstance(raised, errors.ValidationError) and len(ep.log) == 0,
                      f"{type(raised).__name__}: {raised}; requests {len(ep.log)}")
        finally:
            ep.stop()
    # an App and a Job with the same id are two identities (kind, id) in 1.2: recorded, not judged
    ep = new_endpoint()
    try:
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            try:
                cluster.deploy(nca.App("same", image="nginx", port=80), nca.Job("same", image="busybox", command=["date"]))
                said = f"accepted, {len(writes(ep))} request"
            except Exception as exc:  # noqa: BLE001
                said = f"{type(exc).__name__}: {exc}; requests {len(ep.log)}"
        say(f"note S3 an App and a Job with the same id (identity is kind and id in 1.2): {said}")
    finally:
        ep.stop()


def same_change(got, want: dict) -> bool:
    return (got.action == want["action"] and got.kind == want["kind"] and got.resource_id == want["resource_id"]
            and got.requires_rollout == want["requires_rollout"] and got.diff == want["diff"])


def s4() -> None:
    say("== S4: the Deployment is built from the answer")
    answers = {
        "batch updated, revision 17": DEPLOYMENT,
        "app created, revision 17": {"id": "d-7", "kind": "app", "resource_id": "api", "app_id": "api", "revision": 17,
                                     "action": "created", "changes": [CHANGE2]},
        "no-op, revision 17 unchanged": {"id": "d-8", "kind": "batch", "resource_id": "app/api", "app_id": None,
                                         "revision": 17, "action": "unchanged", "changes": []},
        "restarted, app kind": {"id": "d-9", "kind": "app", "resource_id": "api", "app_id": "api", "revision": 17,
                                "action": "restarted", "changes": []},
    }
    for name, answer in answers.items():
        ep = new_endpoint()
        try:
            ep.on("POST", "/v3/deploy", ok(answer))
            with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
                d = cluster.deploy(app(0), app(1))
                reqs = writes(ep)
            check(f"S4 {name}: revision {answer['revision']} (not the status route's 16)",
                  d.revision == answer["revision"] and type(d.revision) is int, d.revision)
            check(f"S4 {name}: id, kind, resource_id, app_id, action as the answer",
                  (d.id, d.kind, d.resource_id, d.app_id, d.action) ==
                  (answer["id"], answer["kind"], answer["resource_id"], answer["app_id"], answer["action"]),
                  (d.id, d.kind, d.resource_id, d.app_id, d.action))
            check(f"S4 {name}: {len(answer['changes'])} changes, each equal to the answer's",
                  len(d.changes) == len(answer["changes"]) and all(same_change(g, w) for g, w in zip(d.changes, answer["changes"])),
                  [(c.action, c.resource_id) for c in d.changes])
            check(f"S4 {name}: 1 request in all (no status read before or after)", len(reqs) == 1,
                  [f"{r.method} {r.path}" for r in reqs])
        finally:
            ep.stop()


def s5() -> None:
    say("== S5: returns when the answer arrives, never waits for pods")
    ep = new_endpoint()
    try:
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            t0 = time.monotonic()
            d = cluster.deploy(app(0))
            fast = time.monotonic() - t0
            time.sleep(1.6)  # a poll would come every second
            reqs = writes(ep)
            check("S5 immediate answer, deployment route says rolling_out: returns in under 1 s", fast < 1.0, f"{fast:.3f} s")
            check("S5 nothing follows the answer in 1.6 s: the only request is the POST", len(reqs) == 1
                  and reqs[0].path == "/v3/deploy", [f"{r.method} {r.path}" for r in reqs])
            t0 = time.monotonic()
            try:
                d.wait_ready(timeout="2s")
                raised = None
            except Exception as exc:  # noqa: BLE001
                raised = exc
            took = time.monotonic() - t0
            check("S5 wait_ready, the separate call, does wait: DeploymentError state timeout after about 2 s",
                  isinstance(raised, errors.DeploymentError) and raised.state == "timeout" and 1.9 < took < 3.5,
                  f"{type(raised).__name__} {took:.2f} s")
            polls = [r for r in writes(ep) if r.path.startswith("/v3/deployments/")]
            check("S5 wait_ready polled the deployment route (so a poll would have been logged)", len(polls) >= 2, len(polls))
            ep.clear()
            ep.on("POST", "/v3/deploy", stall(1.0, then=ok(DEPLOYMENT)))
            ep.on("GET", "/v3/deployments/*", ok(ROLLING))
            t0 = time.monotonic()
            d = cluster.deploy(app(0))
            took = time.monotonic() - t0
            check("S5 an answer delayed by 1.0 s: returns at 1.0 s to 1.5 s, with the revision", 0.95 < took < 1.5 and d.revision == 17,
                  f"{took:.3f} s")
            check("S5 no other request after the delayed answer", len(writes(ep)) == 1, len(writes(ep)))
    finally:
        ep.stop()


def s6() -> None:
    say("== S6: no async client")
    names = [n for n in dir(nca) if "async" in n.lower()]
    check("S6 the package exports no name with 'async'; deploy is not a coroutine function",
          not names and not __import__("inspect").iscoroutinefunction(nca.Cluster.deploy), names)


def main() -> int:
    say(f"python {sys.version.split()[0]}  sdk {nca.__file__}  version {nca.__version__}")
    for step in (s1, s2, s3, s4, s5, s6):
        step()
    failed = [c for c in CHECKS if not c[1]]
    if OUT:
        (OUT / "requests.tsv").write_text("case\tmethod\ttarget\tquery\tIf-Match\tIdempotency-Key\tbody fields\trefresh_images\n"
                                          + "\n".join(ROWS) + "\n")
    say(f"{'PASS' if not failed else 'FAIL'}: {len(CHECKS) - len(failed)} of {len(CHECKS)} checks hold" +
        ("" if not failed else "; failed: " + "; ".join(c[0] for c in failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
