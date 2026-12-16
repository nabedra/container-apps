#!/usr/bin/env python3
"""PYFT-007: enrol the idle machines of ``helpers/shared/fleet.sh up`` (FLEET_SIZE=6) into one cluster, and give back an SDK client.

Controllers m1 (init), m2 (``--ingress``) and m4; workers m3, m5 and m6. m4 stays empty: it is the endpoint that the check pauses. Labels:
``ctl=y`` on m1 and m2 (jobs and never-ready apps are placed with ``requires={"ctl": "y"}``, so nothing of them sits on a machine that is
drained or paused); ``pool=d`` on the workers m3 and m5 (every drain case places its app with ``requires={"pool": "d"}``, so a pod always has
the other worker to move to) and ``own=<machine name>`` on every worker (a selector that can place a pod on that machine alone). m6 is the
spare worker with ``pool=spare``: a drain that completes leaves its machine ``draining`` until it is removed, so the check that completes a
drain uses m6 and nothing else touches it.

Machine IDs are given in the order of joining (m4 is machine 3), so every name is mapped to an ID by the machine's address.
The admin key is kept in ``$LIVE_WORK/key-src`` (0600) by ``restore_lib`` and is never printed.
"""
from __future__ import annotations

import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import restore_lib as R  # noqa: E402

WORKERS = {"m3": "d", "m5": "d", "m6": "spare"}


def enroll(log=print) -> str:
    """Init, join and label; returns the admin key (a secret: never print it)."""
    key = R.init_cluster("m1", os.environ["LIVE_PREFIX"])
    log("init on m1 done")
    for name, role, ingress, labels in (("m2", "controller", True, None), ("m4", "controller", False, None),
                                        *((w, "worker", False, {"pool": pool, "own": w}) for w, pool in WORKERS.items())):
        rc, body, took = R.join(name, "m1", role=role, labels=labels, ingress=ingress)
        log(f"join {name} as {role}: rc {rc} in {took:.1f} s")
        if rc:
            raise RuntimeError(f"join of {name} failed: {str(body)[:200]}")
    api = R.Api(R.ip("m1"), key)
    if not R.wait_until("six active machines", lambda: R.machines_active(api, 6), 180, every=3, log=log):
        raise RuntimeError("the machines did not become active")
    ids = machine_ids(api)
    for name in ("m1", "m2"):
        st, body = api.call("POST", f"/v3/machines/{ids[name]}:label", body={"labels": {"ctl": "y"}})
        log(f"label {name} (machine {ids[name]}) ctl=y: {st}")
        if st not in (200, 204):
            raise RuntimeError(f"label of {name}: {st} {str(body)[:150]}")
    return key


def machine_ids(api) -> dict[str, str]:
    """Machine name (m1..m6) -> machine ID, read by address."""
    by_address = {m["address"].rsplit(":", 1)[0]: m["id"] for m in api.items("/v3/machines")}
    return {f"m{n}": by_address[R.ip(f"m{n}")] for n in range(1, 7)}


def sdk_cluster(nca, name="m2", key=None):
    key = key or R.read_key("src")
    return nca.Cluster(f"https://{R.ip(name)}:7400", api_key=key)


if __name__ == "__main__":
    enroll(lambda s: print(time.strftime("%H:%M:%S"), s, flush=True))
