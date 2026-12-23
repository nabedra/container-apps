#!/usr/bin/env python3
"""COR-124: four controllers on a fleet of five idle machines (``fleet.sh up`` with FLEET_SIZE=5, binary installed).

m1 inits, m2 joins as a controller with ``--ingress``, m3 and m4 join as controllers. Three of them become voters and the
fourth a standby (``role`` of ``GET /v3/local/status``). m5 stays idle: it is the fresh machine every seed restores on.
Every machine also gets a context ``c124`` that names its own endpoint (the admin key goes in through stdin, never logged).
The admin key is kept in $LIVE_WORK/key-src (mode 0600).
"""
import json
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402


def say(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def role(m):
    rc, body = R.nca(m, "status")
    return body["local"].get("role") if isinstance(body, dict) and "local" in body else str(body)[:80]


def main():
    if os.path.exists(R.keyfile("src")):  # a repeat of the part after the joins (the first call stopped on the role read)
        key = R.read_key("src")
        say("cluster already initialised and joined; settling only")
    else:
        key = R.init_cluster("m1", R.P)
        say("init on m1 done")
        for m, ingress in (("m2", True), ("m3", False), ("m4", False)):
            rc, body, took = R.join(m, "m1" if m == "m2" else "m2", role="controller", ingress=ingress)
            say(f"join {m} rc {rc} {took:.1f} s", "" if rc == 0 else str(body)[:200])
            if rc:
                sys.exit(2)
    api = R.Api(R.ip("m1"), key)

    def settled():
        st = api.get("/v3/cluster/status")
        ms = api.items("/v3/machines")
        roles = {m: role(m) for m in ("m1", "m2", "m3", "m4")}
        ok = len(ms) == 4 and all(x["state"] == "active" for x in ms) and sorted(roles.values()) == ["standby", "voter", "voter", "voter"]
        return {"status": st, "roles": roles} if ok else None

    s = R.wait_until("3 voters and 1 standby", settled, 300, every=3, log=say)
    if not s:
        say("NOT SETTLED", {m: role(m) for m in ("m1", "m2", "m3", "m4")})
        sys.exit(3)
    say("roles", s["roles"], "leader", s["status"].get("leader_id"), "voters", s["status"].get("voter_ids"))
    for m in ("m1", "m2", "m3", "m4"):
        rc, out, err = R.mx(m, "nca", "context", "add", "c124", "--endpoint", f"https://{R.ip(m)}:7400", "--api-key-stdin",
                            input=(key + "\n").encode())
        say(f"context on {m} rc {rc}")
        if rc:
            sys.exit(4)
    json.dump({"roles": s["roles"], "leader": s["status"].get("leader_id"), "voter_ids": s["status"].get("voter_ids")},
              open(os.path.join(R.WORK, "enroll.json"), "w"))
    say("enrolled; load", R.load())


if __name__ == "__main__":
    main()
