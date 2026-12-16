#!/usr/bin/env python3
"""PYEDGE-004, live part: requests that only the server rejects raise ValidationError with a request_id.

Run on the WSL host against the Docker cluster of ``~/nca123/bin/live`` (3 controllers m1, m2, m4 and a worker m3,
release nca-99c364ed), one ``Cluster`` of the SDK under test:

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3.11 live_check.py [--sdk SRC] [--out DIR]

Expectation, written before the run, from docs/api/v3.md ("Validation errors", "Certificates / Checks"): each of the
5 calls below passes every offline check of the SDK (the objects are built and the call is made), reaches the
daemon, and the daemon answers `400 invalid`, which the SDK raises as ``ValidationError`` with ``code`` "invalid",
``status`` 400 and a non-empty ``request_id``. The 5 are different requests with different reasons:

  L1  deploy of an app whose image is a repository the fixture registry does not hold (unknown tag: "the registry
      refuses ... or the tag is unknown: 400 invalid, before anything is committed", path ``image``);
  L2  deploy of an app whose ``connects_to`` names a request-woken app (``Autoscale(min=0)`` with a route; the
      woken app is deployed first and must be accepted): "``connects_to`` names a request-woken app: 400 invalid";
  L3  deploy that makes an app request-woken (``Autoscale(min=0)`` and a route) while another app connects to it:
      "An app another app connects to becomes request-woken: 400 invalid", path ``scale.min``;
  L4  deploy of an infrastructure job (``infrastructure=True``) that handles ``capacity.needed`` on a cluster
      without ``machine_scale``: "A responder for ``capacity.needed`` and no ``machine_scale``: 400 invalid".
      (First run: the job was an ordinary job, which is not a responder, the daemon accepted it and L4 failed;
      that was a mistake of the check, not of the product: only infrastructure jobs are responders, as
      docs/testing/1.2.2/daemon/evidence/machine_scale/VMS-001.md S10 and daemon/src/state/responders.rs say.
      L4 was corrected and the live part run once more, see the note.)
  L5  ``certificates.add(b"not a certificate")``: "A file is none of the accepted kinds: 400 invalid".

Contrast, not counted: a call the SDK refuses itself (``apps.get("A/b")``) raises ValidationError with no request_id
and sends nothing. Every app and job made here is removed at the end. Exit 0 when the 5 hold.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys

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


def say(text: str) -> None:
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


def check(name: str, passed: bool, detail: object = "") -> bool:
    CHECKS.append((name, bool(passed), str(detail)))
    say(f"{'ok  ' if passed else 'FAIL'} {name}" + (f"  [{detail}]" if str(detail) else ""))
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
MISSING = f"{live.SUBNET}.29:5000/live/p4-no-such-image:1"
ENDPOINT = f"https://{live.ip_of('m2')}:7400"
KW = dict(reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s", command=["sh", "-c", "exec sleep 3600"])


def server_rejection(name: str, call) -> dict | None:
    """The call must raise ValidationError sent by the daemon: status 400, code invalid, a request_id."""
    try:
        call()
    except nca.errors.ValidationError as exc:
        rid = exc.request_id
        check(f"{name}: raised ValidationError, code invalid, status 400, non-empty request_id",
              exc.code == "invalid" and exc.status == 400 and isinstance(rid, str) and bool(rid),
              f"code={exc.code} status={exc.status} request_id={rid!r} path={exc.path!r}")
        say(f"    message: {str(exc)[:160]!r}")
        return {"request_id": rid, "path": exc.path, "message": str(exc)}
    except Exception as exc:  # noqa: BLE001
        check(f"{name}: raised ValidationError", False, f"{type(exc).__name__}: {str(exc)[:160]}")
        return None
    check(f"{name}: raised ValidationError", False, "the call returned")
    return None


def main() -> int:
    cluster = nca.Cluster(ENDPOINT, api_key=live.api_key(), timeout="60s")
    st = cluster.status()
    say(f"endpoint {ENDPOINT}  python {sys.version.split()[0]}  load {load()}  tag {TAG}")
    say(f"sdk {os.path.dirname(os.path.realpath(nca.__file__))}  tree sha256 {tree_hash()}")
    say(f"cluster {st.name}  revision {st.revision}  leader {st.leader_id}  voters {list(st.voter_ids)}  "
        f"machines {st.machine_count}  quorum {st.quorum_available}")
    machines = cluster.machines.list()
    say("machines: " + ", ".join(f"{m.id}:{m.role}:{m.state}" for m in machines))
    check("the cluster has 3 controllers (voters) and a quorum", len(st.voter_ids) == 3 and st.quorum_available,
          f"{len(st.voter_ids)} voters")
    reasons: list[dict] = []
    made: list[str] = []
    woken, source, target, linked, cap = (f"p4w-{TAG}", f"p4s-{TAG}", f"p4t-{TAG}", f"p4u-{TAG}", f"p4c-{TAG}")
    try:
        say("== contrast: a call the SDK refuses itself")
        try:
            cluster.apps.get("A/b")
        except nca.errors.ValidationError as exc:
            check("local refusal: ValidationError with no request_id (sent nothing)", exc.request_id is None,
                  f"request_id={exc.request_id!r}")
        say("== L1: an image that the registry does not hold")
        r = server_rejection("L1 unknown image", lambda: cluster.deploy(nca.App(f"p4a-{TAG}", image=MISSING, port=8080, **KW)))
        r and reasons.append(r)
        say("== L2: connects_to names a request-woken app")
        cluster.deploy(nca.App(woken, image=IMAGE, port=8080, scale=nca.Autoscale(min=0, max=2),
                               routes=[f"{woken}.example.com"], **KW))
        made.append(woken)
        check("L2 setup: the request-woken app (min 0 and a route) is accepted", True, woken)
        r = server_rejection("L2 connects_to a request-woken app",
                             lambda: cluster.deploy(nca.App(source, image=IMAGE, port=8080, connects_to=[woken], **KW)))
        r and reasons.append(r)
        say("== L3: an app that another app connects to becomes request-woken")
        cluster.deploy(nca.App(target, image=IMAGE, port=8080, **KW), nca.App(linked, image=IMAGE, port=8080, connects_to=[target], **KW))
        made += [target, linked]
        check("L3 setup: an app and an app that connects to it are accepted", True, f"{target} <- {linked}")
        r = server_rejection("L3 a connected-to app becomes request-woken", lambda: cluster.deploy(
            nca.App(target, image=IMAGE, port=8080, scale=nca.Autoscale(min=0, max=2), routes=[f"{target}.example.com"], **KW)))
        r and reasons.append(r)
        say("== L4: a responder for capacity.needed and no machine_scale")
        r = server_rejection("L4 capacity.needed responder", lambda: cluster.deploy(
            nca.Job(cap, image=IMAGE, on=["capacity.needed"], infrastructure=True, **KW)))
        r and reasons.append(r)
        say("== L5: a certificate file that is none of the accepted kinds")
        r = server_rejection("L5 certificates.add(garbage)", lambda: cluster.certificates.add(b"not a certificate"))
        r and reasons.append(r)
    finally:
        try:
            cluster.jobs.remove(cap)
        except nca.errors.NotFoundError:
            pass
        except Exception as exc:  # noqa: BLE001
            say(f"cleanup: jobs.remove({cap}) -> {type(exc).__name__}")
        for ident in reversed(made):
            try:
                cluster.apps.remove(ident)
            except Exception as exc:  # noqa: BLE001
                say(f"cleanup: apps.remove({ident}) -> {type(exc).__name__}")
    ids = [r["request_id"] for r in reasons]
    check("the 5 rejections carry 5 different request ids and different messages",
          len(reasons) == 5 and len(set(ids)) == 5 and len({r["message"] for r in reasons}) == 5, f"{len(reasons)} rejections")
    failed = [c for c in CHECKS if not c[1]]
    say(f"load {load()}")
    say(f"{'PASS' if not failed else 'FAIL'}: {len(failed)} of {len(CHECKS)} checks failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
