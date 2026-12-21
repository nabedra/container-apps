#!/usr/bin/env python3
"""COR-063, the "until the pod is replaced by a new generation" part alone, with a longer window.

In the full run (check.py) three of five old pods were still in the pod list and readable when the 240 s
window ended, because the new pods of those apps were still starting (their processes exit three times
first). This part deploys the five exit apps again and reads the old pod id every 2 s until the cluster
refuses it, up to 900 s, writing every change of the pod list and of the read.

Usage: replace.py OUT_DIR      (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = sys.argv[1]
sys.argv = [sys.argv[0], OUT]
sys.path.insert(0, HERE)
import check as C  # noqa: E402
from nabedra_container_apps import Cluster  # noqa: E402

EVENTS = []


def ev(name, **data):
    EVENTS.append({"t": round(time.monotonic() - C.T0, 1), "event": name, **data})
    C.say(f"{name} {json.dumps(data, default=C.jdefault)[:300]}")


def main():
    os.makedirs(OUT, exist_ok=True)
    c1 = Cluster(f"https://{C.live.ip_of('m1')}:7400", api_key=C.live.api_key())
    wid = f"{int(C.WORKER[1:]):016d}"
    c1.machines.label(wid, {"vm": "3"})
    c1.deploy(*[C.exit_app(n, 1) for n in C.EX])
    ev("deployed ex1..ex5 generation 1")
    C.live.wait_until("pods listed", lambda: all(len(c1.apps.pods(a)) == 1 for a in C.EX), 180, every=3)
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        rows = C.containers()
        if all(rows.get(a) and rows[a][0]["run"] == C.EXITS + 1 and rows[a][0]["state"] == "running" for a in C.EX):
            break
        time.sleep(5)
    time.sleep(20)
    old = {a: c1.apps.pods(a)[0].id for a in C.EX}
    ev("generation 1 settled", old=old, load=open("/proc/loadavg").read().strip())
    c1.deploy(*[C.exit_app(n, 2) for n in C.EX])
    t0 = time.monotonic()
    ev("deployed generation 2")
    refused, readable_for, full = {}, {a: None for a in C.EX}, {}
    last = {a: None for a in C.EX}
    while time.monotonic() - t0 < 900 and len(refused) < len(C.EX):
        for a in C.EX:
            if a in refused:
                continue
            at = round(time.monotonic() - t0, 1)
            pods = [(p.id, p.generation, p.state, p.ready) for p in c1.apps.pods(a)]
            o = C.outcome(c1, a, old[a])
            if o["ok"]:
                readable_for[a] = at
                if a not in full:
                    lines, dt = C.read(c1, a, old[a], None)
                    f = C.judge(a, lines, C.EXITS + 1, None)
                    full[a] = {"after_s": at, "lines": f["lines"], "runs_returned": f["runs_returned"], "required_ok": f["required_ok"],
                               "stream_sha256": C.stream_hash(lines)}
            sig = (o["ok"], o.get("error"), tuple(pods))
            if sig != last[a]:
                last[a] = sig
                ev("change", app=a, after_s=at, pods=pods, read_ok=o["ok"], error=o.get("error"), message=o.get("message"))
            if not o["ok"]:
                refused[a] = {"after_s": at, **o}
        time.sleep(2)
    result = {"old": old, "refused": refused, "readable_for_s": readable_for, "full_read_while_draining": full,
              "events": EVENTS, "load": open("/proc/loadavg").read().strip()}
    for a in C.EX:
        pods = [(p.id, p.generation, p.state) for p in c1.apps.pods(a)]
        result.setdefault("final_pods", {})[a] = pods
        C.check(f"{a}: old pod id readable (all runs) until replaced, then refused", a in refused and full.get(a, {}).get("required_ok"),
                required=False, readable_for_s=readable_for[a], refused=refused.get(a), full=full.get(a), pods=pods)
    for a in C.EX:
        c1.apps.remove(a)
    ev("removed ex1..ex5")
    with open(os.path.join(OUT, "replace.json"), "w") as f:
        json.dump(result, f, indent=1, sort_keys=True, default=C.jdefault)
    return 0


if __name__ == "__main__":
    sys.exit(main())
