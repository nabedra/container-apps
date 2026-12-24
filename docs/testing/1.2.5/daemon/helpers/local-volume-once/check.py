#!/usr/bin/env python3
"""A pod that returns to the machine storing its 50Gi local volume, on a machine with 90 GiB allocatable disk.

Each of the three steps (stop and start; redeploy; redeploy while stopped, then start) runs on a freshly deployed app:
the pod must be ready within 10 s and the machine's available disk must be the same figure before and after.
Guards, beside: another 50Gi app and a new 45Gi volume of the same slot must stay pending with no container.
Needs the cluster of RES-301's up.sh (m3 carries the label res301=shrink). Usage: check.py OUT_DIR
"""
import os, sys, time, json
H = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(H, "..", "..", "..", "..", "1.2.2-backlog", "helpers", "shared"))
import restore_lib as R  # noqa: E402
from nabedra_container_apps import App, Cluster, Volume  # noqa: E402

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
KEY = R.read_key("main")
IMG = f"{R.REGISTRY}/live/busybox:stable"
API = R.Api(R.ip("m1"), KEY)
CL = Cluster(f"https://{R.ip('m1')}:7400", api_key=KEY)
CMD = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1 & wait $!; done"]
GI = 1 << 30
RESULTS = []
LOG = open(os.path.join(OUT, "check.log"), "w")


def say(t):
    line = time.strftime("%H:%M:%S ", time.gmtime()) + t
    print(line, flush=True)
    LOG.write(line + "\n"); LOG.flush()


def check(cid, ok, detail):
    RESULTS.append((cid, bool(ok)))
    say(f"{'PASS' if ok else 'FAIL'} {cid}: {detail}")


machines = API.call("GET", "/v3/machines")[1]["items"]
IDS = {m["id"]: "m%d" % (int(m["address"].split(":")[0].rsplit(".", 1)[1]) - 10) for m in machines}
M3 = next(i for i, n in IDS.items() if n == "m3")


def disk():
    r = API.call("GET", f"/v3/machines/{M3}")[1]["resources"]
    return {k: r[k]["disk"] for k in ("allocatable", "allocated", "available")}


def pods(app):
    return API.call("GET", f"/v3/apps/{app}/pods")[1].get("items", [])


def brief(ps):
    return [(IDS.get(p.get("machine_id")), p["state"], p.get("generation"), p.get("message")) for p in ps]


def containers(app):
    return [(r["id"][:12], r["status"]) for r in R.inner_ps("m3") if r["alloc"].startswith(app + "/")]


def deploy(app, rev=0, vols=(("data", "50Gi"),)):
    CL.deploy(App(app, image=IMG, command=CMD, port=None, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="3s",
                  scale=1, env={"REV": str(rev)}, requires={"res301": "shrink"},
                  volumes={f"/{n}": Volume(n, type="local", size=z, retain=False) for n, z in vols}))


def generation(app):
    return CL.apps.status(app).generation


def ready_after(app, t0, gen, limit):
    while time.time() < t0 + limit:
        ps = pods(app)
        if len(ps) == 1 and ps[0]["state"] == "ready" and ps[0].get("generation") == gen:
            return round(time.time() - t0, 2)
        time.sleep(0.2)
    return None


def stays_pending(cid, app, gen, seconds=8):
    end, ran, last = time.time() + seconds, False, []
    while time.time() < end:
        last = pods(app)
        ran |= any(p.get("machine_id") and p.get("generation") == gen for p in last)
        time.sleep(1)
    check(cid, not ran and any(p["state"] == "pending" for p in last), f"for {seconds} s: {brief(last)}")


def remove(app):
    CL.apps.remove(app)
    end = time.time() + 60
    while time.time() < end and (pods(app) if API.call("GET", f"/v3/apps/{app}/pods")[0] == 200 else []):
        time.sleep(0.3)
    while time.time() < end and any(v.app_id == app for v in CL.volumes.list()):
        time.sleep(0.3)
    while time.time() < end and disk()["allocated"]:
        time.sleep(0.3)


def stop(app):
    CL.apps.stop(app)
    end = time.time() + 40
    while time.time() < end and (containers(app) and any("Up" in s for _, s in containers(app))):
        time.sleep(0.3)
    while time.time() < end and any(p["state"] != "pending" for p in pods(app)):
        time.sleep(0.3)
    time.sleep(1)


def mx_marker(app, write):
    cid = next(c for c, s in containers(app) if "Up" in s)
    cmd = "echo kept > /data/marker; cat /data/marker" if write else "cat /data/marker"
    rc, out, _ = R.mx("m3", "docker", "exec", cid, "sh", "-c", cmd)
    return out.decode().strip()


def step(name, app, action):
    say(f"--- {name}: fresh app {app}")
    deploy(app)
    t = ready_after(app, time.time(), generation(app), 60)
    before = disk()
    if t is None:
        check(f"{name}-first-deploy", False, f"never ready: {brief(pods(app))}")
        return
    say(f"{name}: first ready; m3 disk {before}; marker {mx_marker(app, True)}")
    t0 = action(app, before)
    gen = generation(app)
    took = ready_after(app, t0, gen, 10)
    check(f"{name}-ready-within-10s", took is not None, f"ready after {took} s; pods {brief(pods(app))}")
    if took is None:
        late = ready_after(app, t0, gen, 40)
        say(f"{name}: watched to 40 s: ready after {late}; pods {brief(pods(app))}; containers on m3 {containers(app)}")
    else:
        time.sleep(5)  # the old generation's release
    after = disk()
    check(f"{name}-available-disk-same", after["available"] == before["available"],
          f"before {before} after {after}")
    if took is not None:
        marker = mx_marker(app, False)
        check(f"{name}-same-volume", marker == "kept", f"marker {marker!r}; containers {containers(app)}")


def stop_start(app, before):
    stop(app)
    s = disk()
    say(f"stop-start: stopped; m3 disk {s}; containers {containers(app)}")
    check("stopped-volume-stays-counted", s["available"] == before["available"], f"available {s['available']}")
    deploy("other")
    stays_pending("guard-other-50Gi-app-while-stopped", "other", generation("other"))
    check("guard-other-no-container", not containers("other"), f"{containers('other')}")
    remove_keep(app_other="other")
    t0 = time.time()
    CL.apps.start(app)
    return t0


def remove_keep(app_other):
    CL.apps.remove(app_other)
    end = time.time() + 30
    while time.time() < end and any(v.app_id == app_other for v in CL.volumes.list()):
        time.sleep(0.3)


def redeploy_running(app, before):
    t0 = time.time()
    deploy(app, rev=1)
    return t0


def redeploy_stopped(app, before):
    stop(app)
    deploy(app, rev=1)
    t0 = time.time()
    CL.apps.start(app)
    return t0


def guard_new_volume():
    say("--- guard: the slot's machine lacks 45Gi for a new volume")
    app = "grow"
    deploy(app)
    ready_after(app, time.time(), generation(app), 60)
    deploy(app, rev=1, vols=(("data", "50Gi"), ("more", "45Gi")))
    stays_pending("guard-new-45Gi-volume-on-the-slot", app, generation(app), 20)
    say(f"guard: m3 disk {disk()}; containers {containers(app)}")
    remove(app)


for name, app, action in (("stop-start", "lva", stop_start), ("redeploy", "lvb", redeploy_running),
                          ("redeploy-stopped-start", "lvc", redeploy_stopped)):
    try:
        step(name, app, action)
    except Exception as e:
        import traceback
        traceback.print_exc()
        check(f"{name}-ran", False, repr(e)[:300])
    try:
        remove(app)
    except Exception as e:
        say(f"cleanup {app}: {e!r}")
try:
    guard_new_volume()
except Exception as e:
    check("guard-new-volume-ran", False, repr(e)[:300])
failed = [c for c, ok in RESULTS if not ok]
say(f"RESULT {len(RESULTS) - len(failed)} held, {len(failed)} failed {failed}")
json.dump(RESULTS, open(os.path.join(OUT, "results.json"), "w"), indent=1)
