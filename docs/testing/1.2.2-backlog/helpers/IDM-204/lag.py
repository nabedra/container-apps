#!/usr/bin/env python3
"""IDM-204 diagnosis: how long after the SDK's confirm answer does each controller accept a new key?

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 lag.py [--n 40] [--out FILE]

For n new keys (``tokens.create(scope="read")`` through the SDK, on a controller chosen by the position), the first request
with the value on each controller is sent as soon as the call returns, and repeated every 5 ms until 200 (limit 5 s). The
time from the return of the call to the first 200, and the number of 401 before it, are written per controller. No value is
printed or kept.
"""
import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
import endpoint as E  # noqa: E402
import rawlib as R  # noqa: E402

live = R.live
nca = E.use_sdk()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=40)
    ap.add_argument("--out")
    a = ap.parse_args()
    key, ca = R.admin_key(), live.ca_pem()
    raws = {m: R.Raw(live.ip_of(m), ca) for m in R.CONTROLLERS}
    st = live.cli("m1", "cluster", "status")
    leader = "m" + str(int(st["leader_id"]))
    rows = []
    for i in range(a.n):
        issuer = R.CONTROLLERS[i % 3]
        c = nca.Cluster(f"https://{live.ip_of(issuer)}:{live.ADMIN_PORT}", api_key=key)
        tok = c.tokens.create(scope="read")
        t_ret = time.time()
        rec = {"i": i, "issuer": issuer, "issuer_role": "leader" if issuer == leader else "follower", "load": float(open("/proc/loadavg").read().split()[0])}
        for m in R.CONTROLLERS:
            n401, first = 0, None
            while True:
                s = raws[m].call("GET", "/v3/cluster/status", None, tok.value)[0]
                if s == 200:
                    first = round((time.time() - t_ret) * 1000, 1)
                    break
                n401 += 1
                if time.time() - t_ret > 5:
                    break
                time.sleep(0.005)
            rec[m] = {"first_200_ms": first, "refused_before": n401}
        c.tokens.revoke(tok.id)
        c.close()
        rows.append(rec)
    late = [(r["i"], m, r[m]["first_200_ms"], r[m]["refused_before"]) for r in rows for m in R.CONTROLLERS if r[m]["refused_before"]]
    worst = max((r[m]["first_200_ms"] or 5000) for r in rows for m in R.CONTROLLERS)
    print(f"{a.n} keys; leader {leader}; first request refused (401) on some controller in {len({x[0] for x in late})} keys, "
          f"{len(late)} of {a.n * 3} (key, controller) pairs; worst first-200 {worst} ms; uptime {open('/proc/loadavg').read().strip()}")
    for x in late:
        print("late", x)
    if a.out:
        Path(a.out).write_text("".join(json.dumps(r) + "\n" for r in rows))


if __name__ == "__main__":
    main()
