#!/usr/bin/env python3
"""PYCOR-010, live part: deploy returns the committed deployment (Python SDK 1.2.2).

Run on the WSL host against the Docker cluster of ``~/nca123/bin/live`` (one client, one ``Cluster``):

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3.11 live_check.py [--sdk SRC] [--out DIR]

The SDK under test is ``$NCA_SDK_SRC`` or ``--sdk`` (default ``sdk/python/src`` of this clone); the same
command runs the negative control by pointing ``--sdk`` at a changed copy.

  L1  one deploy creates an app, then 20 sequential deploys each change one env value of it. For each deploy,
      the returned ``revision`` is the previous one plus 1 and equals the next ``cluster.status().revision``
      read through the same ``Cluster``. The first one is the creation: the revision read before it, plus 1.
      Each ``Deployment`` equals the raw answer of the daemon in ``id``, ``kind``, ``resource_id``, ``app_id``,
      ``revision``, ``action`` and ``changes`` (the answer is captured by a wrapper around the transport call,
      which changes nothing).
  L2  a deploy that changes nothing keeps the revision (returned and read), action ``unchanged``, no changes.
  L3  an app whose container never becomes ready (it runs, nothing listens on its port, its health check fails):
      the deploy returns within 5 s, with the revision read next; the app is still not ready after that, and
      ``wait_ready`` (the call that waits) times out.
Exit 0 when all hold.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 5))
ap = argparse.ArgumentParser()
ap.add_argument("--sdk", default=os.environ.get("NCA_SDK_SRC") or os.path.join(ROOT, "sdk", "python", "src"))
ap.add_argument("--out", default=None)
ARGS = ap.parse_args()
sys.path.insert(0, ARGS.sdk)
import nabedra_container_apps as nca  # noqa: E402

OUT = ARGS.out
LOG = open(os.path.join(OUT, "live.log"), "w") if OUT and os.path.isdir(OUT) else None
CHECKS: list[tuple[str, bool, str]] = []
ROWS: list[str] = []


def say(text: str) -> None:
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


def check(name: str, passed: bool, detail: object = "") -> bool:
    CHECKS.append((name, bool(passed), str(detail)))
    say(f"{'ok  ' if passed else 'FAIL'} {name}" + (f"  [{detail}]" if detail != "" else ""))
    return bool(passed)


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def tree_hash() -> str:
    pkg = os.path.dirname(os.path.realpath(nca.__file__))
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(pkg):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if name.endswith(".py"):
                path = os.path.join(dirpath, name)
                h.update(os.path.relpath(path, pkg).encode() + b"\0")
                with open(path, "rb") as fh:
                    h.update(fh.read() + b"\0")
    return h.hexdigest()


TAG = os.urandom(2).hex()
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
ENDPOINT = f"https://{live.ip_of('m2')}:7400"
KW = dict(image=IMAGE, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
RAW: list[object] = []


def spy(cluster: object) -> None:
    """Keep the raw answer of every ``POST /v3/deploy``; the call itself is unchanged."""
    transport = cluster._transport  # type: ignore[attr-defined]
    original = transport.request

    def request(method, path, *args, **kwargs):  # type: ignore[no-untyped-def]
        answer = original(method, path, *args, **kwargs)
        if method == "POST" and path == "/v3/deploy":
            RAW.append(json.loads(json.dumps(answer)))
        return answer

    transport.request = request


def same(deployment: object, raw: dict) -> list[str]:
    """The fields in which a Deployment differs from the raw answer (empty when equal)."""
    bad = [f for f in ("id", "kind", "resource_id", "app_id", "revision", "action") if getattr(deployment, f) != raw.get(f)]
    changes = getattr(deployment, "changes")
    if len(changes) != len(raw.get("changes", [])):
        bad.append("changes")
    else:
        for got, want in zip(changes, raw["changes"]):
            if (got.action, got.kind, got.resource_id, got.requires_rollout, got.diff) != (
                    want["action"], want["kind"], want["resource_id"], want["requires_rollout"], want["diff"]):
                bad.append("changes")
                break
    return bad


def main() -> int:
    ids = {"web": f"p10-web-{TAG}", "stuck": f"p10-stuck-{TAG}"}
    os.environ["NCA_API_KEY"] = live.api_key()
    cluster = nca.Cluster(ENDPOINT, api_key=live.api_key(), timeout="60s")
    spy(cluster)
    say(f"endpoint {ENDPOINT}  image {IMAGE}  tag {TAG}  python {sys.version.split()[0]}  load {load()}")
    say(f"sdk {os.path.dirname(os.path.realpath(nca.__file__))}  tree sha256 {tree_hash()}")
    st = cluster.status()
    say(f"cluster {st.name}  revision {st.revision}  leader {st.leader_id}  machines {st.machine_count}")

    def web(v: int) -> object:
        return nca.App(ids["web"], port=None, env={"V": str(v)}, command=["sh", "-c", "exec sleep 3600"], **KW)

    try:
        # L1: the creation and 20 deploys that each change one env value
        say("== L1: 1 creation and 20 sequential deploys, each changing one env value")
        previous = cluster.status().revision
        say(f"revision before the first deploy: {previous}")
        ROWS.append("n\tv\taction\tkind\tresource_id\tapp_id\tchanges\trevision returned\tprevious+1\tstatus().revision\tseconds\tload")
        seen = []
        for n in range(21):
            t0 = time.monotonic()
            d = cluster.deploy(web(n))
            took = time.monotonic() - t0
            after = cluster.status().revision
            raw = RAW[-1]
            differ = same(d, raw)
            ok_plus = d.revision == previous + 1
            ok_status = after == d.revision
            want_action = "created" if n == 0 else "updated"
            ROWS.append("\t".join(map(str, [n, n if n else "(create)", d.action, d.kind, d.resource_id, d.app_id,
                                            ",".join(f"{c.action}:{c.kind}:{c.resource_id}:{sorted(c.diff)}" for c in d.changes),
                                            d.revision, previous + 1, after, f"{took:.3f}", load()])))
            seen.append((n, d.revision, previous + 1, after, took))
            check(f"L1 deploy {n}: revision {d.revision} = previous {previous} + 1", ok_plus, d.revision)
            check(f"L1 deploy {n}: status().revision {after} equals the returned revision {d.revision}", ok_status, after)
            check(f"L1 deploy {n}: Deployment equals the daemon's raw answer (id, kind, resource_id, app_id, revision, action, changes)",
                  not differ, differ or raw["id"])
            check(f"L1 deploy {n}: action {d.action}, 1 change on {ids['web']}",
                  d.action == want_action and len(d.changes) == 1 and d.changes[0].resource_id == ids["web"],
                  [(c.action, c.kind, c.resource_id) for c in d.changes])
            previous = d.revision
        say(f"L1 seconds per deploy: min {min(s[4] for s in seen):.3f} max {max(s[4] for s in seen):.3f}  load {load()}")
        last = cluster.apps.get(ids["web"])
        check("L1 the committed app holds the last value V=20", last.env.get("V") == "20", last.env)

        # L2: a no-op
        say("== L2: a deploy that changes nothing")
        d = cluster.deploy(web(20))
        after = cluster.status().revision
        row = same(d, RAW[-1])
        check(f"L2 no-op: revision {d.revision} equals the previous {previous}", d.revision == previous, d.revision)
        check(f"L2 no-op: status().revision {after} equals the returned revision", after == d.revision, after)
        check("L2 no-op: action unchanged and no changes", d.action == "unchanged" and d.changes == [],
              (d.action, len(d.changes)))
        check("L2 no-op: Deployment equals the daemon's raw answer", not row, row or RAW[-1]["id"])
        say(f"L2 no-op answer: kind {d.kind} resource_id {d.resource_id} app_id {d.app_id} id {d.id}")
        ROWS.append("\t".join(map(str, ["noop", 20, d.action, d.kind, d.resource_id, d.app_id, "", d.revision, previous, after, "", load()])))
        previous = d.revision

        # L3: a container that never becomes ready
        say("== L3: an app whose container never becomes ready")
        stuck = nca.App(ids["stuck"], port=8080, health="/", command=["sh", "-c", "exec sleep 3600"], **KW)
        say(f"load {load()}")
        t0 = time.monotonic()
        d = cluster.deploy(stuck)
        took = time.monotonic() - t0
        after = cluster.status().revision
        check(f"L3 deploy of the never-ready app returns in {took:.3f} s (bound 5 s)", took < 5.0, f"{took:.3f} s")
        check(f"L3 revision {d.revision} = previous {previous} + 1 and equals status().revision {after}",
              d.revision == previous + 1 and after == d.revision, (d.revision, after))
        check("L3 Deployment equals the daemon's raw answer", not same(d, RAW[-1]), RAW[-1]["id"])
        s = cluster.apps.status(ids["stuck"])
        check("L3 the app is not ready when the call has returned", s.ready_pods == 0 and s.state != "ready",
              f"state {s.state} ready_pods {s.ready_pods} desired {s.desired_pods}")
        t0 = time.monotonic()
        try:
            d.wait_ready(timeout="4s")
            raised = None
        except Exception as exc:  # noqa: BLE001
            raised = exc
        waited = time.monotonic() - t0
        check("L3 wait_ready(timeout='4s'), the call that waits, ends with DeploymentError state timeout (the app is still not ready)",
              isinstance(raised, nca.errors.DeploymentError) and raised.state == "timeout" and 3.5 < waited < 6.0,
              f"{type(raised).__name__} {getattr(raised, 'state', '')} {waited:.2f} s")
        say(f"L3 never-ready deploy took {took:.3f} s; load {load()}")
        ROWS.append("\t".join(map(str, ["stuck", "-", d.action, d.kind, d.resource_id, d.app_id, "", d.revision, previous + 1, after, f"{took:.3f}", load()])))
    finally:
        for key in ("web", "stuck"):
            try:
                cluster.apps.remove(ids[key])
            except Exception as exc:  # noqa: BLE001 - tidy-up
                say(f"cleanup {key}: {type(exc).__name__}: {str(exc)[:100]}")
        cluster.close()
    failed = [c for c in CHECKS if not c[1]]
    if OUT and os.path.isdir(OUT):
        with open(os.path.join(OUT, "live_deploys.tsv"), "w") as f:
            f.write("\n".join(ROWS) + "\n")
    say(f"{'PASS' if not failed else 'FAIL'}: {len(CHECKS) - len(failed)} of {len(CHECKS)} checks hold" +
        ("" if not failed else f"; {len(failed)} failed, first: " + "; ".join(c[0] for c in failed[:3])))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
