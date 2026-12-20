#!/usr/bin/env python3
"""IDM-204 diagnosis of the 3.1 failures of the counted run (the first request with a new key, sent right after the SDK's
confirm answered, was refused with 401 on some controllers).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 lag2.py [--n 40] [--threads 4] [--out FILE]

As in check.py's case 3.1: ``tokens.create(scope="admin")`` through the SDK on a controller chosen by the position, then at once
one ``GET /v3/cluster/status`` with the value on a controller other than the issuer's (the first request of the case), then the
same request every 5 ms until 200 (limit 5 s). Written per trial: the issuer, the probed controller and its role (leader or
follower), the status of the first request, the number of 401, the time to the first 200. Several threads run trials at the same
time, like the seeds of the counted run. No value is printed or kept.
"""
import argparse
import json
import random
import sys
import threading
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
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--out")
    a = ap.parse_args()
    key, ca = R.admin_key(), live.ca_pem()
    raws = {m: R.Raw(live.ip_of(m), ca) for m in R.CONTROLLERS}
    leader = "m" + str(int(live.cli("m1", "cluster", "status")["leader_id"]))
    rows, lock = [], threading.Lock()

    def work(t):
        rng = random.Random(f"lag2/{t}")
        for i in range(a.n // a.threads):
            issuer = rng.choice(R.CONTROLLERS)
            probe = rng.choice([m for m in R.CONTROLLERS if m != issuer])
            c = nca.Cluster(f"https://{live.ip_of(issuer)}:{live.ADMIN_PORT}", api_key=key)
            tok = c.tokens.create(scope="admin")
            t_ret = time.time()
            first = raws[probe].call("GET", "/v3/cluster/status", None, tok.value)[0]
            n401, t200 = (1 if first == 401 else 0), (0.0 if first == 200 else None)
            while first != 200 and t200 is None:
                if time.time() - t_ret > 5:
                    break
                time.sleep(0.005)
                s = raws[probe].call("GET", "/v3/cluster/status", None, tok.value)[0]
                if s == 200:
                    t200 = round((time.time() - t_ret) * 1000, 1)
                elif s == 401:
                    n401 += 1
            c.tokens.revoke(tok.id)
            c.close()
            with lock:
                rows.append({"thread": t, "i": i, "issuer": issuer, "issuer_role": "leader" if issuer == leader else "follower",
                             "probe": probe, "probe_role": "leader" if probe == leader else "follower", "first_status": first,
                             "refused_before_200": n401, "first_200_ms": t200, "load": float(open("/proc/loadavg").read().split()[0])})

    ths = [threading.Thread(target=work, args=(t,)) for t in range(a.threads)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    refused = [r for r in rows if r["first_status"] != 200]
    print(f"{len(rows)} trials, leader {leader}; first request refused in {len(refused)}: "
          f"{[(r['issuer_role'], r['probe_role'], r['refused_before_200'], r['first_200_ms']) for r in refused]}; "
          f"uptime {open('/proc/loadavg').read().strip()}")
    if a.out:
        Path(a.out).write_text("".join(json.dumps(r) + "\n" for r in rows))


if __name__ == "__main__":
    main()
