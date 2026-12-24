#!/usr/bin/env python3
"""RES-301, after the counted run: the two parts of it that failed, each once, on the same cluster.

``grow``: the extra 2 GiB seen right after an ephemeral volume was added to an app with a local volume. Container
removal is delayed 2 s to hold the window open; every answer of ``GET /v3/machines`` is kept with the pod list.

``responder``: the check ``responder-run`` of ``check.py fixtures`` caught no attempt, because its own handler answered
the volume request before the attempt was placed (the daemon then skips the run as obsolete). Here the request is
answered only after the attempt was seen.

    diagnose.py OUT      (cluster of up.sh, empty)
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
OUT = sys.argv[1]

import restore_lib as R  # noqa: E402
from nabedra_container_apps import App, Cluster, Job, Volume  # noqa: E402

KEY = R.read_key("main")
IMG = f"{R.REGISTRY}/live/busybox:stable"
CMD = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1 & wait $!; done"]
API = R.Api(R.ip("m1"), KEY)
CL = Cluster(f"https://{R.ip('m1')}:7400", api_key=KEY)
MACHINES = API.items("/v3/machines")


def say(text):
    print(f"{time.strftime('%H:%M:%S', time.gmtime())} {text}", flush=True)


def pods():
    return [p for m in MACHINES for p in API.items(f"/v3/machines/{m['id']}/pods")]


def resources():
    return {m["id"][-1]: m["resources"] for m in API.items("/v3/machines")}


def app(volumes, rev):
    return App("grow", image=IMG, command=CMD, port=None, reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="5s",
               env={"REV": str(rev)}, volumes=volumes)


def grow():
    for m in ("m1", "m2", "m3", "m4"):
        R.mx(m, "sh", "-ec", "echo 2 > /run/res301/delay")
    loc = Volume("loc", type="local", size="10Gi", retain=False)
    CL.deploy(app({"/loc": loc}, 0))
    end = time.time() + 60
    while time.time() < end and [p["state"] for p in pods()] != ["ready"]:
        time.sleep(0.3)
    host = next(k for k, r in resources().items() if r["allocated"]["disk"])
    say(f"before: machine {host} allocated disk {resources()[host]['allocated']['disk']}, pods "
        f"{[(p['id'], p['generation'], p['state']) for p in pods()]}")
    seen, timeline = None, []
    t0 = time.time()
    CL.deploy(app({"/loc": loc, "/eph": Volume("eph", size="2Gi")}, 1))
    while time.time() < t0 + 40:
        before = pods()
        res = resources()
        vols = API.items("/v3/volumes")
        after = pods()
        key = lambda ps: sorted((p["id"], p["generation"], p["state"]) for p in ps)
        if key(before) != key(after):
            continue
        row = (res[host]["allocated"]["disk"], res[host]["available"]["disk"], key(after),
               sorted((v["name"], v["type"], v["machine_id"][-1:] if v["machine_id"] else None) for v in vols))
        timeline.append({"t": round(time.time() - t0, 2), "allocated_disk": row[0], "available_disk": row[1],
                         "pods": row[2], "volumes": row[3]})
        if row != seen:
            say(f"+{time.time() - t0:5.2f}s allocated disk {row[0]} pods {row[2]} volumes {row[3]}")
            seen = row
        if [p["generation"] for p in after] == [2] and after[0]["state"] == "ready":
            break
    for m in ("m1", "m2", "m3", "m4"):
        R.mx(m, "sh", "-ec", "echo 0 > /run/res301/delay")
    over = [r for r in timeline if r["allocated_disk"] == 12 << 30 and not any(p[1] == 2 for p in r["pods"])]
    say(f"grow: {len(over)} of {len(timeline)} readings have 12 GiB allocated while no pod of the new generation is listed"
        + (f", from +{over[0]['t']}s to +{over[-1]['t']}s" if over else ""))
    CL.apps.remove("grow")
    end = time.time() + 60
    while time.time() < end and (pods() or any(r["allocated"]["disk"] for r in resources().values())):
        time.sleep(0.3)
    say(f"removed: allocated disk {[r['allocated']['disk'] for r in resources().values()]}")
    return timeline


def responder():
    infra = Cluster(f"https://{R.ip('m1')}:7400", api_key=CL.tokens.create(scope="infrastructure", expires_in="30m").value)
    CL.deploy(Job("res301-vh", image=IMG, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")],
                  infrastructure=True, command=["sh", "-c", "sleep 8"], reserved_cpu=0.1, reserved_memory="32Mi",
                  stop_timeout="1s", timeout="30s"))
    before = resources()["1"]
    CL.deploy(App("resp", image=IMG, command=CMD, port=None, reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="5s",
                  volumes={"/shr": Volume("shr", type="shared", size="20Gi", retain=False)}))
    found = None
    end = time.time() + 30
    while time.time() < end and not found:
        run = [p for p in pods() if (p.get("run_id") or "").startswith("hr-")]
        if run:
            res = resources()
            if [p["id"] for p in pods() if (p.get("run_id") or "").startswith("hr-")] == [p["id"] for p in run]:
                found = {"pod": run[0], "resources": res, "pods": pods()}
        time.sleep(0.2)
    if found:
        for p in found["pods"]:
            say(f"  pod {p['id']} machine {p['machine_id'][-1]} {p['state']} reserved {p['reserved_cpu']} {p['reserved_memory']}")
        for m, r in sorted(found["resources"].items()):
            say(f"  m{m}: allocated {r['allocated']} responder_allocated {r['responder_allocated']} responder_reserved {r['responder_reserved']}")
    else:
        say("responder: no attempt caught")
    for row in infra.volumes.list():
        if row.state == "creating":
            infra.volumes.failed(row.request_id, "diagnosis over")
    CL.apps.remove("resp")
    return {"before_m1": before, "found": found}


out = {"grow": grow(), "responder": responder()}
with open(os.path.join(OUT, "diagnose.json"), "w") as fh:
    json.dump(out, fh)
