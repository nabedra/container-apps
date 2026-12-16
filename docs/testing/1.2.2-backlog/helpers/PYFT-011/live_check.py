#!/usr/bin/env python3
"""PYFT-011, live part: the class raised follows what is known, on a cluster of 3 controllers (+1 worker).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 live_check.py [--sdk DIR] [--out DIR]    (cluster up: live prepare + enroll)

Run on the WSL host. The client attaches to controller m1 (https://<m1>:7400). The key is read in memory from the
live work directory and never printed. Exit 0 when every expectation holds.

EXPECTATIONS (fixed before the run; source: the record PYFT-011, docs/api/v2.md section 5 "503 unavailable ->
UnavailableError: no quorum/leader ... the write was not proposed" and section 6.2, which docs/api/v3.md keeps:
"Keep the previous transport rules (v2.md) for ... errors"; no reading in README.md changes it)

L1. 2 of 3 controllers stopped (`systemctl stop nca` on m2 and m4), client attached to m1, which stays up:
    each of these writes raises exactly UnavailableError: secrets.set (repeatable), apps.stop (repeatable),
    cluster.deploy of a new app (repeatable), jobs.run (non-repeatable), apps.restart (non-repeatable).
    "The request was never proposed and took no effect": after the two controllers are back, the secret has the
    version it had, the app has the same generation and is not stopped, the job has the same number of runs, and
    the app the deploy named does not exist.
L2. The attached controller stopped (`systemctl stop nca` on m1, the machine is up and port 7400 refuses), the other
    two controllers up: secrets.set, jobs.run (non-repeatable), apps.restart (non-repeatable) and status (a read)
    raise exactly TransportError: no attempt can have reached a daemon.
L3. The attached controller's machine gone (`docker stop` of m4's container; its address answers nothing), client
    attached to m4: secrets.set, jobs.run and status raise exactly TransportError. Extra to the record's sentence.
Not judged, only recorded: the status, code and message each error carries, the time each call took, status() and
apps.list() with no quorum.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
parser = argparse.ArgumentParser()
parser.add_argument("--sdk", default=None)
parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYFT-011" / "live"))
ARGS = parser.parse_args()
if ARGS.sdk:
    os.environ["NCA_SDK_SRC"] = str(Path(ARGS.sdk).resolve())

import live  # noqa: E402  (shared/live.py: uses LIVE_PREFIX and LIVE_SUBNET_PREFIX)
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
FAILURES: list[str] = []
ROWS: list[dict] = []
LOCK = threading.Lock()
REGISTRY = f"{live.SUBNET}.29:5000"
IMAGE = f"{REGISTRY}/live/busybox:stable"
KW = dict(image=IMAGE, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
SERVE = "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"


def say(tag, **fields):
    with LOCK:
        print(tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def check(name, cond, detail=""):
    say("CHECK", name=name, ok=bool(cond), detail=detail)
    if not cond:
        with LOCK:
            FAILURES.append(f"{name}: {detail}")
    return bool(cond)


def cluster_at(machine):
    return nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key())


def call(phase, machine, label, kind, fn, expect):
    """One call from a client attached to ``machine``; the error class must be exactly ``expect``."""
    cluster = cluster_at(machine)
    t0 = time.monotonic()
    exc, value = None, None
    try:
        value = fn(cluster)
    except Exception as e:  # noqa: BLE001
        exc = e
    elapsed = time.monotonic() - t0
    cluster.close()
    row = dict(phase=phase, attached=machine, call=label, kind=kind, expected=expect.__name__ if expect else "success",
               raised=type(exc).__name__ if exc else "-", status=getattr(exc, "status", None),
               code=getattr(exc, "code", None), message=(getattr(exc, "message", None) or "")[:160],
               elapsed_s=round(elapsed, 1), load=os.getloadavg()[0])
    ROWS.append(row)
    say("CALL", **row)
    if expect is not None:
        check(f"{phase} {label} raises exactly {expect.__name__}", exc is not None and type(exc) is expect,
              f"raised {row['raised']}: {row['message']}")
    return exc, value


def settled(cluster):
    ms = cluster.machines.list()
    st = cluster.status()
    return len(ms) == 4 and all(m.state == "active" for m in ms) and len(st.voter_ids) == 3 and st.leader_id is not None \
        and st.quorum_available


def main():
    src = Path(nca.__file__).parent
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    say("START", sdk=nca.__version__, tree_sha256=h.hexdigest(), python=sys.version.split()[0], uptime=os.popen("uptime").read().strip(),
        prefix=live.PREFIX, subnet=live.SUBNET)
    binary = live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0]
    version = live.mx("m1", "nca", "--version").strip()
    say("BINARY", sha256=binary, version=version)

    # --- preflight: 3 controllers, a leader, quorum, one worker; the targets
    c = cluster_at("m1")
    live.wait_until("settled cluster", lambda: settled(c), 180, 3)
    st = c.status()
    say("TOPOLOGY", leader=st.leader_id, voters=st.voter_ids, quorum_available=st.quorum_available, machines=st.machine_count)
    check("preflight: 3 voters, a leader, quorum", len(st.voter_ids) == 3 and st.leader_id and st.quorum_available)
    web = nca.App("p11-web", port=8080, health="/", command=["sh", "-c", SERVE], **KW)
    job = nca.Job("p11-job", command=["sh", "-c", "echo finished"], **KW)
    c.deploy(web, job).wait_ready(timeout="3m")
    c.secrets.set("p11-sec", "value-one-placeholder")
    before = dict(secret=c.secrets.get("p11-sec").version, generation=c.apps.status("p11-web").generation,
                  stopped=c.apps.status("p11-web").stopped, runs=len(c.jobs.runs.list(job_id="p11-job")))
    say("BEFORE", **before)
    c.close()

    # --- L1: 2 of 3 controllers stopped, attached to m1
    live.mx("m2", "systemctl", "stop", "nca")
    live.mx("m4", "systemctl", "stop", "nca")
    say("L1", stopped=["m2", "m4"], attached="m1")
    c = cluster_at("m1")
    seen = None
    for _ in range(40):
        try:
            seen = c.status().quorum_available
        except Exception as e:  # noqa: BLE001
            seen = f"{type(e).__name__}"
        if seen is False:
            break
        time.sleep(2)
    say("L1-QUORUM", quorum_available_seen_by_m1=seen)
    for label, kind, fn in [
        ("secrets.set", "repeatable", lambda cl: cl.secrets.set("p11-sec", "value-two-placeholder")),
        ("apps.stop", "repeatable", lambda cl: cl.apps.stop("p11-web")),
        ("cluster.deploy(new app)", "repeatable", lambda cl: cl.deploy(nca.App("p11-extra", port=8080, health="/", command=["sh", "-c", SERVE], **KW))),
        ("jobs.run", "non_repeatable", lambda cl: cl.jobs.run("p11-job")),
        ("apps.restart", "non_repeatable", lambda cl: cl.apps.restart("p11-web")),
    ]:
        call("L1", "m1", label, kind, fn, errors.UnavailableError)
    for label, fn in [("status", lambda cl: cl.status()), ("apps.list", lambda cl: cl.apps.list())]:
        call("L1-info", "m1", label, "read", fn, None)
    c.close()
    live.mx("m2", "systemctl", "start", "nca")
    live.mx("m4", "systemctl", "start", "nca")
    c = cluster_at("m1")
    live.wait_until("cluster settled after L1", lambda: settled(c), 240, 3)
    after = dict(secret=c.secrets.get("p11-sec").version, generation=c.apps.status("p11-web").generation,
                 stopped=c.apps.status("p11-web").stopped, runs=len(c.jobs.runs.list(job_id="p11-job")))
    say("AFTER-L1", **after)
    check("L1 took no effect: secret version, app generation, stopped flag and run count unchanged", after == before,
          f"before {before} after {after}")
    try:
        c.apps.get("p11-extra")
        extra = True
    except errors.NotFoundError:
        extra = False
    check("L1 took no effect: the app named by the refused deploy does not exist", not extra)
    c.close()

    # --- L2: the attached controller stopped (daemon down, machine up)
    live.mx("m1", "systemctl", "stop", "nca")
    say("L2", stopped=["m1"], attached="m1")
    for label, kind, fn in [
        ("secrets.set", "repeatable", lambda cl: cl.secrets.set("p11-sec", "value-three-placeholder")),
        ("jobs.run", "non_repeatable", lambda cl: cl.jobs.run("p11-job")),
        ("apps.restart", "non_repeatable", lambda cl: cl.apps.restart("p11-web")),
        ("status", "read", lambda cl: cl.status()),
    ]:
        call("L2", "m1", label, kind, fn, errors.TransportError)
    live.mx("m1", "systemctl", "start", "nca")
    c = cluster_at("m2")
    live.wait_until("cluster settled after L2", lambda: settled(c), 240, 3)
    c.close()

    # --- L3: the attached controller's machine gone (container stopped), attached to m4, three calls in parallel
    victim = live.container("m4")
    subprocess.run(["docker", "stop", "-t", "5", victim], check=True, capture_output=True)
    say("L3", stopped=["m4 (container)"], attached="m4")
    threads = []
    for label, kind, fn in [
        ("secrets.set", "repeatable", lambda cl: cl.secrets.set("p11-sec", "value-four-placeholder")),
        ("jobs.run", "non_repeatable", lambda cl: cl.jobs.run("p11-job")),
        ("status", "read", lambda cl: cl.status()),
    ]:
        t = threading.Thread(target=call, args=("L3", "m4", label, kind, fn, errors.TransportError))
        t.start()
        threads.append(t)
    for t in threads:
        t.join()
    subprocess.run(["docker", "start", victim], check=True, capture_output=True)
    c = cluster_at("m1")
    try:
        live.wait_until("cluster settled after L3", lambda: settled(c), 300, 5)
        say("RECOVERED", after="L3")
    except TimeoutError as e:
        say("RECOVERED", after="L3", error=str(e))
    c.close()

    with open(OUT / "calls.tsv", "w", encoding="utf-8") as handle:
        keys = list(ROWS[0])
        handle.write("\t".join(keys) + "\n")
        for r in ROWS:
            handle.write("\t".join(str(r[k]) for k in keys) + "\n")
    say("END", uptime=os.popen("uptime").read().strip(), failures=len(FAILURES))
    print(f"{'PASS' if not FAILURES else 'FAIL'}: {len(FAILURES)} failures", flush=True)
    for f in FAILURES:
        print("  ", f)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
