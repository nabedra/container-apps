#!/usr/bin/env python3
"""COR-016 on a live cluster of 3 controllers: a drain moves every pod off machine 2.

Expectations are in ``expectations.md``. Runs on the WSL host beside a cluster made by ``up.sh`` (SDK of this clone;
the admin key is read from ``$LIVE_WORK/key-main`` and never printed).

    check.py live OUT       the record's precondition once, then m2 is removed and joined again
    check.py seeds OUT      one drain per seed (COR016_SEEDS, default 0..49); m2 is removed and joined again after each
    check.py control OUT    the live case only, for the mutant: nothing is waited for past the 90 s bound

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, COR016_SEEDS.
"""
import gzip
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
PART, OUT = sys.argv[1], sys.argv[2]
os.makedirs(OUT, exist_ok=True)

import restore_lib as R  # noqa: E402
from nabedra_container_apps import App, Cluster, ContainerAppsError, UnavailableError  # noqa: E402

KEY = R.read_key("main")
IMG = f"{R.SUBNET}.29:5000/live/busybox:stable"
NAMES = ["m1", "m2", "m3"]
DRAINED = "m2"
ELSEWHERE = ["m1", "m3"]
SDK = {m: Cluster(f"https://{R.ip(m)}:7400", api_key=KEY) for m in NAMES}
APIS = {m: R.Api(R.ip(m), KEY) for m in NAMES}
BOUND_S = 90.0      # "the call returns within 90 s"
SIGTERM_S = 2.0     # "processes exit within 2 s of SIGTERM"
RETRIES, RESENDS, PROCS, RESULTS = [], [], [], []

# A web server that exits D seconds after SIGTERM, with status 0 (D is at most 0.5: a loaded host adds to it).
SCRIPT = 'httpd -f -p 8080 -h /tmp & p=$!; trap "sleep $D; kill $p; exit 0" TERM; wait $p'


def say(text):
    print(f"{time.strftime('%H:%M:%S', time.gmtime())} {text}", flush=True)


def load():
    return " ".join(open("/proc/loadavg").read().split()[:3])


def check(cid, ok, detail):
    RESULTS.append({"id": cid, "ok": bool(ok), "detail": detail, "t": time.time(), "load": load()})
    say(f"{'PASS' if ok else 'FAIL'} {cid}: {detail}")
    return bool(ok)


# ----- the cluster side -----------------------------------------------------------------------------------------

def resend(what, fn):
    """A call of the setup or the teardown, never the drain: an ``UnavailableError`` that outlasted the SDK's own
    retries is sent again for up to 30 s from the first such answer, and counted."""
    end = None
    while True:
        try:
            return fn()
        except UnavailableError as exc:
            end = end or time.time() + 30
            RESENDS.append({"t": time.time(), "what": what, "answer": str(exc)[:160], "load": load()})
            say(f"resend {what}: {str(exc)[:160]}")
            if time.time() >= end:
                raise
            time.sleep(1)


def raw(method, path, via="m1"):
    """A raw /v3 call; a 503 without a leader is sent again for up to 30 s and counted."""
    end = time.time() + 30
    while True:
        st, out = APIS[via].call(method, path)
        if st == 503 and "leader" in json.dumps(out) and time.time() < end:
            RETRIES.append({"t": time.time(), "method": method, "path": path, "via": via, "answer": str(out)[:120]})
            time.sleep(1)
            continue
        return st, out


def get(path, via="m1"):
    st, out = raw("GET", path, via=via)
    if st != 200:
        raise RuntimeError(f"GET {path} via {via} -> {st} {str(out)[:200]}")
    return out


def machines():
    return {"m" + m["address"].split(":")[0].rsplit(".", 1)[1][1:]: m for m in get("/v3/machines")["items"]}


def mid(name):
    return machines()[name]["id"]


def voters():
    s = get("/v3/cluster/status")
    return sorted(s["voter_ids"]), s.get("leader_id")


def pods_of(app):
    st, out = raw("GET", f"/v3/apps/{app}/pods")
    if st == 404:
        return []
    if st != 200:
        raise RuntimeError(f"pods of {app}: {st} {str(out)[:200]}")
    return out["items"]


def containers(name, every=False):
    """Containers of a machine's inner Docker (``docker ps``, with ``-a`` when ``every``)."""
    args = ["ps", "--no-trunc", "--format",
            '{{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Label "nca.alloc"}}\t{{.Label "nca.op"}}']
    if every:
        args.insert(1, "-a")
    rows = []
    for line in R.inner(name, *args).splitlines():
        f = line.split("\t")
        if len(f) == 5:
            rows.append({"id": f[0], "name": f[1], "status": f[2], "alloc": f[3], "op": f[4]})
    return rows


def pod_containers(name):
    """Running pod containers (label ``nca.alloc``): {alloc: container id}."""
    return {c["alloc"]: c["id"] for c in containers(name) if c["alloc"]}


def host_started_at(name):
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}} {{.State.StartedAt}}", R.ctr(name)],
                       capture_output=True, text=True, timeout=60)
    return r.stdout.strip()


def watch_docker():
    """One ``docker events`` stream of every machine's inner Docker into OUT."""
    since = str(int(time.time()) - 1)
    for name in NAMES:
        f = open(os.path.join(OUT, f"docker-events-{name}.jsonl"), "w")
        cmd = ["docker", "exec", R.ctr(name), "docker", "events", "--since", since, "--format", "{{json .}}",
               "--filter", "type=container"]
        for a in ("create", "start", "die", "stop", "kill", "destroy"):
            cmd += ["--filter", f"event={a}"]
        PROCS.append(subprocess.Popen(cmd, stdout=f, stderr=subprocess.DEVNULL))


def docker_events(name):
    out = []
    with open(os.path.join(OUT, f"docker-events-{name}.jsonl")) as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def events_after(cursor):
    items, cur = [], cursor
    while True:
        end = None
        while True:
            rc, out = R.nca("m1", "events", "--cursor", str(cur), "--limit", "1000")
            page = out.get("items") if rc == 0 and isinstance(out, dict) else None
            if page is not None:
                break
            end = end or time.time() + 30
            RESENDS.append({"t": time.time(), "what": "nca events", "answer": str(out)[:160], "load": load()})
            if time.time() >= end:
                raise RuntimeError(f"events: rc {rc} {str(out)[:200]}")
            time.sleep(1)
        if not page:
            return items
        items += page
        cur = max(e["id"] for e in page)


LAST_EVENT = [0]


def last_event_id():
    page = events_after(LAST_EVENT[0])
    if page:
        LAST_EVENT[0] = max(e["id"] for e in page)
    return LAST_EVENT[0]


def event_line(e):
    d = e.get("data") or {}
    return {"id": e["id"], "type": e["type"], "timestamp": e.get("timestamp"), "app_id": e.get("app_id") or d.get("app_id"),
            "machine_id": e.get("machine_id") or d.get("machine_id"), "pod_id": d.get("pod_id")}


def wait(predicate, timeout, every=0.5, what=""):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)[:200]
        time.sleep(every)
    if what:
        say(f"wait timed out: {what} {last or ''}")
    return None


def need(value, what):
    if not value:
        raise RuntimeError(f"setup: {what}")
    return value


def web(app_id, scale, delay, key=None):
    """``stop_timeout`` stays the default of 30 s."""
    return App(app_id, image=IMG, port=8080, scale=scale, command=["sh", "-c", SCRIPT], env={"D": str(delay)},
               reserved_cpu=0.02, reserved_memory="16Mi", requires={key: "1"} if key else {})


def label(name, key, value="1"):
    resend(f"label {name}", lambda: SDK["m1"].machines.label(mid(name), {key: value}))


def full_elsewhere(pods, scale, ids):
    return len(pods) == scale and all(p["ready"] and p["machine_id"] in ids for p in pods)


# ----- one drain ------------------------------------------------------------------------------------------------

def cycle(tag, plan, control=False):
    """Put the apps on m2, drain m2, read everything. The apps and the machine are left for ``teardown``."""
    key = f"cor016{tag}"
    apps = [(f"{tag}-a", plan["na"], plan["da"]), (f"{tag}-b", plan["nb"], plan["db"])]
    probe = f"{tag}-p"
    rec = {"tag": tag, "plan": plan, "key": key, "apps": {a: n for a, n, _ in apps}, "probe": probe, "load_start": load()}
    label(DRAINED, key)
    deployer = SDK[plan["deploy_via"]]
    specs = [web(a, n, d, key) for a, n, d in apps]
    if plan["order"] == "together":
        resend("deploy", lambda: deployer.deploy(*specs))
    else:
        for s in specs if plan["order"] == "a-first" else list(reversed(specs)):
            resend("deploy", lambda s=s: deployer.deploy(s))
    m2 = mid(DRAINED)
    need(wait(lambda: all(full_elsewhere(pods_of(a), n, {m2}) for a, n, _ in apps), 90), f"{tag}: pods not ready on m2")
    for m in ELSEWHERE:
        label(m, key)  # room on machines 1 and 3
    elsewhere = {mid(m) for m in ELSEWHERE}
    rec["machine_ids"] = {n: v["id"] for n, v in machines().items()}
    time.sleep(plan["settle"])

    # precondition, read right before the call
    before = {a: pods_of(a) for a, _, _ in apps}
    old = pod_containers(DRAINED)
    states = {n: v["state"] for n, v in machines().items()}
    rec["before"] = {"pods": before, "m2_pod_containers": old, "m2_docker_ps": containers(DRAINED),
                     "states": states, "voters": voters(), "m2_host": host_started_at(DRAINED)}
    ready_on_m2 = sum(1 for ps in before.values() for p in ps if p["ready"] and p["machine_id"] == m2)
    rec["precondition"] = {"ready_pods_on_m2": ready_on_m2, "apps": len(before), "pod_containers_on_m2": len(old),
                           "ok": ready_on_m2 >= 3 and len(before) == 2 and len(old) == ready_on_m2
                           and set(states.values()) == {"active"}}
    cursor = last_event_id()

    # the call
    box = {}

    def call():
        try:
            SDK[plan["via"]].machines.drain(m2)
        except ContainerAppsError as exc:
            box.update(raised=type(exc).__name__, message=str(exc))
        except BaseException as exc:  # noqa: BLE001
            box.update(raised=type(exc).__name__, message=str(exc)[:300])
        box["t_end"] = time.time()
        box["end_mono"] = time.monotonic()

    rec["load_at_call"] = load()
    t_call, mono = time.time(), time.monotonic()
    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    committed = wait(lambda: get(f"/v3/machines/{m2}/drain")["state"] != "none" and time.time(), 30, 0.1, "drain committed")
    rec["committed_seen_s"] = None if not committed else round(committed - t_call, 3)
    time.sleep(plan["probe_offset"])
    t_probe = time.time()
    # fits anywhere: m2 must take none of it
    resend("deploy of the extra app", lambda: SDK[plan["probe_via"]].deploy(web(probe, plan["probe_scale"], 0)))
    rec["probe_sent_s"] = round(t_probe - t_call, 3)
    thread.join(max(0.0, BOUND_S - (time.monotonic() - mono)))
    returned = not thread.is_alive()

    # read at the return (or at the 90 s bound when the call has not returned)
    t_read = time.time()
    ps_running = containers(DRAINED)
    ps_all = containers(DRAINED, every=True)
    m2_pods = get(f"/v3/machines/{m2}/pods")["items"]
    after = {a: pods_of(a) for a, _, _ in apps}
    m2_state = get(f"/v3/machines/{m2}")["state"]
    rec["call"] = {"via": plan["via"], "returned_within_90s": returned, "raised": box.get("raised"),
                   "message": box.get("message"), "t_call": t_call,
                   "took_s": round(box["end_mono"] - mono, 3) if "end_mono" in box else None,
                   "read_from_s": round(t_read - t_call, 3), "read_to_s": round(time.time() - t_call, 3)}
    rec["at_return"] = {"m2_docker_ps": ps_running, "m2_docker_ps_a": ps_all, "m2_machine_pods": m2_pods,
                        "app_pods": after, "m2_state": m2_state}
    if not returned and not control:
        thread.join(700)
        rec["call"]["ended_later"] = {"raised": box.get("raised"), "message": box.get("message"),
                                      "took_s": round(box["end_mono"] - mono, 3) if "end_mono" in box else None}

    probe_ready = None
    if not control:
        probe_ready = wait(lambda: full_elsewhere(pods_of(probe), plan["probe_scale"], elsewhere) and pods_of(probe), 60)
    else:
        time.sleep(3)
        probe_ready = full_elsewhere(pods_of(probe), plan["probe_scale"], elsewhere) and pods_of(probe)
    rec["probe_pods"] = probe_ready or pods_of(probe)
    if plan.get("after_probe") and not control:
        late = f"{tag}-q"
        resend("deploy after the drain", lambda: SDK["m1"].deploy(web(late, 2, 0)))
        got = wait(lambda: full_elsewhere(pods_of(late), 2, elsewhere) and pods_of(late), 60)
        rec["after_probe"] = {"app": late, "ready_elsewhere": bool(got), "pods": got or pods_of(late)}
        watch, t0 = [], time.time()
        while time.time() - t0 < 30:
            watch.append({"t": round(time.time() - t0, 1), "pod_containers": len(pod_containers(DRAINED)),
                          "machine_pods": len(get(f"/v3/machines/{m2}/pods")["items"]),
                          "state": get(f"/v3/machines/{m2}")["state"]})
            time.sleep(1)
        rec["watch_after"] = watch

    # the end of the cycle
    time.sleep(1)
    rec["end"] = {"m2_pod_containers": pod_containers(DRAINED), "m2_machine_pods": get(f"/v3/machines/{m2}/pods")["items"],
                  "m2_state": get(f"/v3/machines/{m2}")["state"], "voters": voters(),
                  "m2_listed": DRAINED in machines(), "m2_host": host_started_at(DRAINED),
                  "drain": get(f"/v3/machines/{m2}/drain")}
    events = [event_line(e) for e in events_after(cursor)]
    rec["events"] = events
    sched_m2 = [e for e in events if e["type"] == "pod.scheduled" and e["machine_id"] == m2]
    dev = docker_events(DRAINED)
    created = [e for e in dev if e.get("Action") == "create" and e.get("timeNano", 0) / 1e9 >= t_call
               and "nca.alloc" in e.get("Actor", {}).get("Attributes", {})]
    rec["landed_on_m2"] = {"pod_scheduled_events": sched_m2,
                           "docker_creates": [e["Actor"]["Attributes"]["nca.alloc"] for e in created]}

    # SIGTERM and exit of each pod that was on m2, from m2's docker events
    stops = {}
    for alloc, cid in old.items():
        mine = [e for e in dev if e.get("Actor", {}).get("ID", e.get("id")) == cid and e.get("timeNano", 0) / 1e9 >= t_call]
        term = next((e for e in mine if e.get("Action") == "kill" and e["Actor"]["Attributes"].get("signal") == "15"), None)
        die = next((e for e in mine if e.get("Action") == "die"), None)
        stops[alloc] = {
            "sigterm_s": None if not term else round(term["timeNano"] / 1e9 - t_call, 3),
            "die_s": None if not die else round(die["timeNano"] / 1e9 - t_call, 3),
            "exit_after_sigterm_s": None if not (term and die) else round((die["timeNano"] - term["timeNano"]) / 1e9, 3),
            "exit_code": None if not die else die["Actor"]["Attributes"].get("exitCode"),
            "other_signals": [e["Actor"]["Attributes"].get("signal") for e in mine
                              if e.get("Action") == "kill" and e["Actor"]["Attributes"].get("signal") != "15"],
        }
    rec["old_pod_stops"] = stops

    # not a pass criterion: the ready pods of each app as the committed events tell them, and when the old copies left
    floor = {}
    for a, n, _ in apps:
        ready = {p["id"] for p in before[a] if p["ready"]}
        low = len(ready)
        for e in events:
            if e["app_id"] != a:
                continue
            if e["type"] == "pod.ready":
                ready.add(e["pod_id"])
            elif e["type"] in ("pod.draining", "pod.stopped"):
                ready.discard(e["pod_id"])
                low = min(low, len(ready))
        floor[a] = {"desired": n, "min_ready_by_events": low}
    rec["ready_floor"] = floor
    rec["load_end"] = load()

    z = rec["at_return"]
    pods_on_m2 = [c for c in z["m2_docker_ps"] if c["alloc"]] + [c for c in z["m2_docker_ps_a"] if c["alloc"]]
    rec["ok"] = {
        "precondition": rec["precondition"]["ok"],
        "sigterm": bool(stops) and all(s["exit_after_sigterm_s"] is not None and s["exit_after_sigterm_s"] <= SIGTERM_S
                                       and s["exit_code"] == "0" and not s["other_signals"] for s in stops.values()),
        "returns_90s": returned and rec["call"]["raised"] is None and rec["call"]["took_s"] <= BOUND_S,
        "zero_pods": not pods_on_m2 and not z["m2_machine_pods"],
        "full_elsewhere": all(full_elsewhere(z["app_pods"][a], n, elsewhere) for a, n, _ in apps),
        "draining": z["m2_state"] == "draining" and rec["end"]["m2_state"] == "draining",
        "nothing_lands": not sched_m2 and not created and not rec["end"]["m2_pod_containers"]
        and not rec["end"]["m2_machine_pods"] and bool(probe_ready)
        and (not plan.get("after_probe") or control or (rec["after_probe"]["ready_elsewhere"]
             and all(w["pod_containers"] == 0 and w["machine_pods"] == 0 and w["state"] == "draining" for w in rec["watch_after"]))),
    }
    return rec


def teardown(rec):
    """Remove the cycle's apps, then remove the drained machine and join it again."""
    ids = [*rec["apps"], rec["probe"]] + ([rec["after_probe"]["app"]] if rec.get("after_probe") else [])
    for a in ids:
        resend(f"remove {a}", lambda a=a: SDK["m1"].apps.remove(a))
    need(wait(lambda: not any(x.split("/")[0] in ids for m in NAMES for x in pod_containers(m)), 120, 1),
         f"containers of {ids} still there")
    t0 = time.time()
    old = mid(DRAINED)
    errors = []

    def removed():
        try:
            SDK["m1"].machines.remove(old)
            return True
        except ContainerAppsError as exc:
            errors.append(f"remove: {type(exc).__name__} {str(exc)[:150]}")
            return False

    need(wait(removed, 90, 3), f"m2 not removed: {errors[-1:]}")
    need(wait(lambda: DRAINED not in machines(), 60, 1), "m2 still listed")

    def joined():
        rc, body, _ = R.join(DRAINED, "m1", role="controller")
        if rc:
            errors.append("join: " + re.sub(r"[A-Za-z0-9_\-.+/=]{40,}", "[redacted]", str(body))[:200])
        return rc == 0

    need(wait(joined, 180, 4), f"m2 did not join again: {errors[-1:]}")
    need(wait(lambda: len(machines()) == 3 and all(v["state"] == "active" for v in machines().values())
              and len(voters()[0]) == 3, 150, 1), "not 3 active machines and 3 voters again")
    for m in ELSEWHERE:
        label(m, rec["key"], None)
    rec["rejoin"] = {"s": round(time.time() - t0, 1), "retries": errors[-5:], "retry_count": len(errors), "voters": voters()}


# ----- the parts ------------------------------------------------------------------------------------------------

LIVE_PLAN = {"na": 2, "nb": 1, "da": 0.5, "db": 0, "order": "together", "deploy_via": "m1", "via": "m1", "settle": 2.0,
             "probe_scale": 2, "probe_offset": 1.0, "probe_via": "m3", "after_probe": True}


def seed_plan(seed):
    rng = random.Random(f"cor016-{seed}")
    na = rng.randint(1, 3)
    return {"na": na, "nb": rng.randint(max(1, 3 - na), 3),
            "da": rng.choice([0, 0.25, 0.5]), "db": rng.choice([0, 0.25, 0.5]),
            "order": rng.choice(["together", "a-first", "b-first"]), "deploy_via": rng.choice(NAMES),
            "via": rng.choice(NAMES), "settle": round(rng.uniform(0, 5), 2), "probe_scale": rng.randint(1, 3),
            "probe_offset": round(rng.uniform(0, 3), 2), "probe_via": rng.choice(NAMES)}


SENTENCES = [
    ("precondition", "machine 2 holds at least 3 ready pods of 2 apps, every machine active"),
    ("sigterm", "each pod on m2 exited 0 within 2 s of SIGTERM, no other signal"),
    ("returns_90s", "machines.drain returns, without error, within 90 s"),
    ("zero_pods", "at the return machine 2 holds 0 pods (docker ps, docker ps -a, the machine's pod list)"),
    ("full_elsewhere", "at the return each app has its full pod count ready on m1 and m3"),
    ("draining", "machine 2 reads draining, at the return and at the end"),
    ("nothing_lands", "no pod lands on machine 2 after the drain commits"),
]


def judge(recs, expected):
    for key, text in SENTENCES:
        good = [r for r in recs if "ok" in r]
        bad = [r["tag"] for r in good if not r["ok"][key]]
        check(key, len(good) == expected and not bad, f"{text}: {len(good) - len(bad)} of {len(good)} drains (expected {expected}); failed {bad}")


def summary(r):
    c = r["call"]
    stops = [s["exit_after_sigterm_s"] for s in r["old_pod_stops"].values()]
    return (f"{r['tag']} pods {r['apps']} via {c['via']}: {c['raised'] or ('returned' if c['returned_within_90s'] else 'NOT RETURNED in 90 s')}"
            f" in {c['took_s']} s; on m2 at return: {sum(1 for x in r['at_return']['m2_docker_ps'] if x['alloc'])} pod containers, "
            f"{len(r['at_return']['m2_machine_pods'])} pods; m2 {r['at_return']['m2_state']}; exit after SIGTERM {stops}; "
            f"ok {[k for k, v in r['ok'].items() if v].__len__()}/7 failed {[k for k, v in r['ok'].items() if not v]}; load {r['load_at_call']}")


def main():
    commit = subprocess.run(["git", "-C", HERE, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    say(f"part {PART}; commit {commit}; load {load()}")
    watch_docker()
    time.sleep(1)
    recs, broken = [], []
    path = os.path.join(OUT, "drains.json.gz")

    def dump():
        with gzip.open(path, "wt") as f:
            json.dump(recs, f, separators=(",", ":"))

    if PART in ("live", "control"):
        seeds = [None]
    else:
        seeds = [int(s) for s in os.environ.get("COR016_SEEDS", ",".join(map(str, range(50)))).split(",")]
    for seed in seeds:
        tag = "live" if seed is None else f"s{seed}"
        try:
            rec = cycle(tag, LIVE_PLAN if seed is None else seed_plan(seed), control=PART == "control")
            rec["seed"] = seed
            recs.append(rec)
            say(summary(rec))
            dump()
            if PART != "control":
                teardown(rec)
                say(f"{tag}: m2 removed and joined again in {rec['rejoin']['s']} s ({rec['rejoin']['retry_count']} retries); load {load()}")
                dump()
        except Exception:  # noqa: BLE001
            broken.append(f"{tag}: {traceback.format_exc()[-1500:]}")
            say(f"stopped by an error at {broken[-1]}")
            if PART != "seeds" or len(broken) >= 3:
                break
            try:
                teardown({"apps": {f"{tag}-a": 0, f"{tag}-b": 0}, "probe": f"{tag}-p", "key": f"cor016{tag}"})
                say(f"{tag}: cleaned up; the next seed runs")
            except Exception:  # noqa: BLE001
                say(f"{tag}: the cleanup failed: {traceback.format_exc()[-800:]}")
                break
    judge(recs, len(seeds))
    dump()
    for p in PROCS:
        p.kill()
    bad = [r["id"] for r in RESULTS if not r["ok"]]
    took = sorted(r["call"]["took_s"] for r in recs if r["call"]["took_s"] is not None)
    stops = sorted(s["exit_after_sigterm_s"] for r in recs for s in r["old_pod_stops"].values() if s["exit_after_sigterm_s"] is not None)
    info = {
        "drains": len(recs), "seeds": [r["seed"] for r in recs],
        "call_s": None if not took else {"min": took[0], "median": took[len(took) // 2], "max": took[-1]},
        "pods_on_m2_before": sum(r["precondition"]["ready_pods_on_m2"] for r in recs),
        "exit_after_sigterm_s": None if not stops else {"n": len(stops), "min": stops[0], "max": stops[-1]},
        "via": {m: sum(1 for r in recs if r["call"]["via"] == m) for m in NAMES},
        "voters_unchanged": sum(1 for r in recs if r["before"]["voters"][0] == r["end"]["voters"][0]),
        "m2_still_listed": sum(1 for r in recs if r["end"]["m2_listed"]),
        "m2_host_not_stopped": sum(1 for r in recs if r["before"]["m2_host"] == r["end"]["m2_host"]),
        "ready_never_below_desired_by_events": sum(1 for r in recs if all(v["min_ready_by_events"] >= v["desired"] for v in r["ready_floor"].values())),
        "drain_states_at_end": sorted({r["end"]["drain"]["state"] for r in recs}),
        "other_containers_on_m2_at_return": sorted({f"{c['name']} (nca.op={c['op']})" for r in recs for c in r["at_return"]["m2_docker_ps"] if not c["alloc"]}),
        "leader_retries_503": RETRIES,
        "setup_resends": RESENDS,
        "stopped_by_error": broken,
    }
    json.dump({"part": PART, "results": RESULTS, "failed": bad, "info": info}, open(os.path.join(OUT, "results.json"), "w"), indent=1)
    say("info " + json.dumps({k: v for k, v in info.items() if k != "seeds"}))
    say(f"{len(RESULTS) - len(bad)} of {len(RESULTS)} checks pass; failed {bad}; 503 no-leader retries {len(RETRIES)}; setup calls sent again {len(RESENDS)}; load {load()}")
    sys.exit(1 if bad or broken else 0)


main()
