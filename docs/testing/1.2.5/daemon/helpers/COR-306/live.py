#!/usr/bin/env python3
"""COR-306, the live part, on the cluster of RES-301's up.sh (4 machines; m3 carries res301=shrink, a plain worker).

Filler apps leave every machine with less free than a test pod asks while each machine's total would hold it; the test
app is deployed with a small app in one cluster.deploy call. Then the exact boundary on m3, and the image of another
architecture. Usage: live.py OUT_DIR [scenario ...]   scenarios: memory cpu disk arch exact
"""
import json, os, re, sys, time
H = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(H, "..", "..", "..", "..", "1.2.2-backlog", "helpers", "shared"))
import restore_lib as R  # noqa: E402
from nabedra_container_apps import App, Cluster, Volume  # noqa: E402

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
WANT = sys.argv[2:] or ["memory", "cpu", "disk", "arch", "exact"]
KEY = R.read_key("main")
IMG = f"{R.REGISTRY}/live/busybox:stable"
ARM = f"{R.REGISTRY}/live/armonly:1"
API = R.Api(R.ip("m1"), KEY)
CL = Cluster(f"https://{R.ip('m1')}:7400", api_key=KEY)
CMD = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1 & wait $!; done"]
MI, GI = 1 << 20, 1 << 30
MACHINES = ["m1", "m2", "m3", "m4"]
RESULTS = []
LOG = open(os.path.join(OUT, "live.log"), "a")


def say(t):
    line = time.strftime("%H:%M:%S ", time.gmtime()) + t
    print(line, flush=True)
    LOG.write(line + "\n"); LOG.flush()


def check(cid, ok, detail):
    RESULTS.append((cid, bool(ok)))
    say(f"{'PASS' if ok else 'FAIL'} {cid}: {detail}")


IDS = {m["id"]: "m%d" % (int(m["address"].split(":")[0].rsplit(".", 1)[1]) - 10)
       for m in API.call("GET", "/v3/machines")[1]["items"]}


def res():
    out = {}
    for i, n in IDS.items():
        out[n] = API.call("GET", f"/v3/machines/{i}")[1]["resources"]
    return out


def pods(app):
    st, out = API.call("GET", f"/v3/apps/{app}/pods")
    return out.get("items", []) if st == 200 else []


def brief(ps):
    return [(IDS.get(p.get("machine_id")), p["state"], p.get("message")) for p in ps]


def containers(app):
    return [(m, r["id"][:12], r["status"]) for m in MACHINES for r in R.inner_ps(m) if r["alloc"].startswith(app + "/")]


def app(name, cpu=0.05, mem="32Mi", scale=1, disk=None, image=IMG, pin=False):
    kw = {}
    if disk:
        kw["volumes"] = {"/d": Volume("d", type="local", size=disk, retain=False)}
    if pin:
        kw["requires"] = {"res301": "shrink"}
    return App(name, image=image, command=CMD, port=None, reserved_cpu=cpu, reserved_memory=mem, stop_timeout="2s",
               scale=scale, **kw)


def ready(name, n, limit=60):
    t = time.time()
    while time.time() < t + limit:
        if sum(p["state"] == "ready" for p in pods(name)) == n:
            return round(time.time() - t, 2)
        time.sleep(0.2)
    return None


def remove(*names):
    for n in names:
        CL.apps.remove(n)
    end = time.time() + 60
    while time.time() < end and any(containers(n) or any(v.app_id == n for v in CL.volumes.list()) for n in names):
        time.sleep(0.5)
    time.sleep(2)


def pending_case(kind, test, asked, pattern):
    t0 = time.time()
    CL.deploy([test, app("small")])
    small = ready("small", 1, 30)
    time.sleep(max(0, 15 - (time.time() - t0)))
    ps = pods("test")
    msg = ps[0].get("message") if ps else None
    status = CL.apps.status("test")
    check(f"{kind}-test-pod-pending", len(ps) == 1 and ps[0]["state"] == "pending" and not ps[0].get("machine_id"), f"{brief(ps)}")
    check(f"{kind}-no-container", not containers("test"), f"{containers('test')}")
    check(f"{kind}-message", bool(msg) and re.search(pattern, msg) is not None,
          f"asked {asked}; pod message {msg!r}; app status message {status.message!r}")
    check(f"{kind}-small-ready", small is not None, f"after {small} s: {brief(pods('small'))}")


def filled(kind, filler, test_of):
    base = res()
    CL.deploy(filler(base))
    ok = ready("fill", 4)
    on = sorted(IDS.get(p.get("machine_id")) for p in pods("fill"))
    free = {m: r["available"] for m, r in res().items()}
    say(f"{kind}: allocatable { {m: r['allocatable'] for m, r in base.items()} }")
    say(f"{kind}: filler ready after {ok} s on {on}; available {free}")
    check(f"{kind}-filler-one-per-machine", on == MACHINES, f"{on}")
    test, asked, pattern, key, need = test_of(base, free)
    check(f"{kind}-setup", all(free[m][key] < need <= base[m]["allocatable"][key] for m in MACHINES),
          f"asks {need}; free {[free[m][key] for m in MACHINES]}; totals {[base[m]['allocatable'][key] for m in MACHINES]}")
    pending_case(kind, test, asked, pattern)
    CL.apps.remove("fill")
    end = time.time() + 60
    while time.time() < end and containers("fill"):
        time.sleep(0.2)
    took = ready("test", 1, 30)
    check(f"{kind}-placed-once-room-appears", took is not None and took <= 5, f"ready {took} s after the filler's containers were gone: {brief(pods('test'))}")
    remove("fill", "test", "small")


ROOM = r"^no machine has room: needs [0-9.]+ CPU, \S+ memory, \S+ disk( on amd64)?$"


def memory():
    def filler(base):
        low = min(r["available"]["memory"] for r in base.values())
        return app("fill", mem=f"{low // MI - 500}Mi", scale=4)

    def test(base, free):
        need = max(f["memory"] for f in free.values()) // MI + 100
        return app("test", mem=f"{need}Mi"), f"{need}Mi", ROOM, "memory", need * MI

    filled("memory", filler, test)


def cpu():
    def filler(base):
        low = min(r["available"]["cpu"] for r in base.values())
        return app("fill", cpu=round(low - 0.5, 3), scale=4)

    def test(base, free):
        need = round(max(f["cpu"] for f in free.values()) + 0.1, 3)
        return app("test", cpu=need), need, ROOM, "cpu", need

    filled("cpu", filler, test)


def disk():
    def filler(base):
        return app("fill", scale=4, disk="60Gi")

    def test(base, free):
        return app("test", disk="40Gi"), "40Gi", ROOM, "disk", 40 * GI

    filled("disk", filler, test)


def arch():
    CL.deploy([app("test", image=ARM), app("small")])
    small = ready("small", 1, 30)
    time.sleep(15)
    ps = pods("test")
    msg = ps[0].get("message") if ps else None
    check("arch-test-pod-pending", len(ps) == 1 and ps[0]["state"] == "pending" and not ps[0].get("machine_id"), f"{brief(ps)}")
    check("arch-no-container", not containers("test"), f"{containers('test')}")
    check("arch-message", bool(msg) and "architecture" in msg, f"pod message {msg!r}; app message {CL.apps.status('test').message!r}")
    check("arch-small-ready", small is not None, f"after {small} s")
    remove("test", "small")


def exact():
    av = res()["m3"]["available"]
    say(f"exact: m3 available {av}")
    for kind, fits, over in (
            ("cpu", {"cpu": av["cpu"]}, {"cpu": round(av["cpu"] + 0.001, 3)}),
            ("memory", {"mem": f"{av['memory'] // MI}Mi"}, {"mem": f"{av['memory'] // MI + 1}Mi"}),
            ("disk", {"disk": f"{av['disk'] // MI}Mi"}, {"disk": f"{av['disk'] // MI + 1}Mi"})):
        CL.deploy(app("fit", pin=True, **fits))
        t = ready("fit", 1, 30)
        check(f"exact-{kind}-fits", t is not None, f"{fits}: {brief(pods('fit'))}")
        remove("fit")
        CL.deploy(app("over", pin=True, **over))
        time.sleep(8)
        ps = pods("over")
        check(f"exact-{kind}-one-more-pending", len(ps) == 1 and ps[0]["state"] == "pending" and not containers("over"),
              f"{over}: {brief(ps)}")
        remove("over")


for name in WANT:
    say(f"--- {name}")
    try:
        {"memory": memory, "cpu": cpu, "disk": disk, "arch": arch, "exact": exact}[name]()
    except Exception as e:
        import traceback
        traceback.print_exc()
        check(f"{name}-ran", False, repr(e)[:300])
        for n in ("fill", "test", "small", "fit", "over"):
            try:
                remove(n)
            except Exception:
                pass
failed = [c for c, ok in RESULTS if not ok]
say(f"RESULT {len(RESULTS) - len(failed)} held, {len(failed)} failed {failed}")
json.dump(RESULTS, open(os.path.join(OUT, f"results-{'-'.join(WANT)}.json"), "w"), indent=1)
