#!/usr/bin/env python3
"""EDGE-020 on a live cluster: a pod larger than every machine is accepted and placed when a large machine joins.

Expectations, sizes, seeds and the instant the 30 s are counted from are in ``expectations.md``. Runs on the WSL host
beside a cluster made by ``up.sh`` (SDK of this clone; the admin key is read from ``$LIVE_WORK/key-main`` and never
printed).

    check.py live OUT    3 machines: the memory app that fits no VM, and the SPEC's "cluster full" deploys
    check.py seeds OUT   the 50 seeds (EDGE020_SEEDS picks them)
    check.py disk OUT    SPEC: an 8 GiB local volume, then the large machine joins

Exit status 0 when every check of the part holds.
"""
import gzip
import json
import os
import random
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
from nabedra_container_apps import App, Cluster, ContainerAppsError, UnavailableError, Volume  # noqa: E402

KEY = R.read_key("main")
IMG = f"{R.SUBNET}.29:5000/live/edge020:v1"
SMALL_MACHINES = ["m1", "m2", "m3"]
LARGE = "m4"
ALL = SMALL_MACHINES + [LARGE]
SDK = {m: Cluster(f"https://{R.ip(m)}:7400", api_key=KEY) for m in SMALL_MACHINES}
APIS = {m: R.Api(R.ip(m), KEY) for m in SMALL_MACHINES}
BOUND_S = 30.0          # "both large pods are ready within 30 s", from the start of the join command
WAIT_S = 90.0           # how long a late pod is still waited for, so that its time is reported
SAMPLE_S = 0.2
BIG_CPU, BIG_MEM_MIB, VOLUME_GIB = 8, 8192, 8
RETRIES, RESULTS, PROCS = [], [], []
# A web server that exits at once, with status 0, on SIGTERM.
SCRIPT = 'httpd -f -p 8080 -h /tmp & p=$!; trap "kill $p; exit 0" TERM; wait $p'
ACTIONS = ("create", "start", "die", "stop", "kill", "restart", "destroy", "oom")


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
    """A call of the SDK: an ``UnavailableError`` that outlasted its own retries is sent again for up to 30 s."""
    end = None
    while True:
        try:
            return fn()
        except UnavailableError as exc:
            end = end or time.time() + 30
            RETRIES.append({"t": time.time(), "what": what, "answer": str(exc)[:160], "load": load()})
            say(f"retry {what}: {str(exc)[:160]}")
            if time.time() >= end:
                raise
            time.sleep(1)


def get(path, via="m1"):
    """A raw GET; a 503 without a leader is sent again for up to 30 s and counted."""
    end = time.time() + 30
    while True:
        st, out = APIS[via].call("GET", path)
        if st == 200:
            return out
        if st == 503 and "leader" in json.dumps(out) and time.time() < end:
            RETRIES.append({"t": time.time(), "what": f"GET {path}", "answer": str(out)[:160], "load": load()})
            time.sleep(0.5)
            continue
        raise RuntimeError(f"GET {path} via {via} -> {st} {str(out)[:200]}")


def name_of(machine):
    """``m<n>`` of a machine record, from its address."""
    return "m" + str(int(machine["address"].split(":")[0].rsplit(".", 1)[1]) - 10)


def machines():
    return {name_of(m): m for m in get("/v3/machines")["items"]}


def pods_of(app):
    st, out = APIS["m1"].call("GET", f"/v3/apps/{app}/pods")
    if st == 404:
        return []
    if st != 200:
        return get(f"/v3/apps/{app}/pods")["items"]
    return out["items"]


def pod_containers(name):
    """Running pod containers of a machine's inner Docker: {app id: [(alloc, container id)]}."""
    out = {}
    for line in R.inner(name, "ps", "--no-trunc", "--format", '{{.ID}}\t{{.Label "nca.alloc"}}').splitlines():
        cid, _, alloc = line.partition("\t")
        if alloc:
            out.setdefault(alloc.split("/")[0], []).append((alloc, cid))
    return out


def inspect(name, cid):
    started, restarts = R.inner(name, "inspect", "-f", "{{.State.StartedAt}}|{{.RestartCount}}", cid).strip().split("|")
    return {"started_at": started, "restarts": int(restarts)}


def watch_docker():
    """One ``docker events`` stream of every machine's inner Docker into OUT."""
    since = str(int(time.time()) - 1)
    for name in ALL:
        f = open(os.path.join(OUT, f"docker-events-{name}.jsonl"), "w")
        cmd = ["docker", "exec", R.ctr(name), "docker", "events", "--since", since, "--format", "{{json .}}",
               "--filter", "type=container"]
        for a in ACTIONS:
            cmd += ["--filter", f"event={a}"]
        PROCS.append(subprocess.Popen(cmd, stdout=f, stderr=subprocess.DEVNULL))


def docker_events():
    """Every container event of a pod container so far: (machine, t, action, app, alloc, container id)."""
    out = []
    for name in ALL:
        with open(os.path.join(OUT, f"docker-events-{name}.jsonl")) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                attrs = e.get("Actor", {}).get("Attributes", {})
                alloc = attrs.get("nca.alloc")
                if alloc:
                    out.append((name, e["timeNano"] / 1e9, e["Action"], alloc.split("/")[0], alloc,
                                e["Actor"]["ID"][:16]))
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
            RETRIES.append({"t": time.time(), "what": "nca events", "answer": str(out)[:160], "load": load()})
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


def wait(predicate, timeout, every=0.5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:  # noqa: BLE001
            say(f"wait: {repr(exc)[:160]}")
        time.sleep(every)
    return None


def app(app_id, cpu, mem_mib, scale=1, volume=False):
    extra = {}
    if volume:
        extra["volumes"] = {"/data": Volume("data", type="local", size=f"{VOLUME_GIB}Gi", retain=False)}
    return App(app_id, image=IMG, port=8080, scale=scale, command=["sh", "-c", SCRIPT], reserved_cpu=cpu,
               reserved_memory=f"{mem_mib}Mi", stop_timeout="10s", **extra)


def deploy(via, specs):
    """``cluster.deploy``: (accepted, receipt id or the error)."""
    t = time.time()
    try:
        receipt = resend("deploy", lambda: SDK[via].deploy(*specs))
        return {"accepted": True, "deployment": receipt.id, "took_s": round(time.time() - t, 3)}
    except ContainerAppsError as exc:
        return {"accepted": False, "error": type(exc).__name__, "message": str(exc)[:400],
                "took_s": round(time.time() - t, 3)}


def remove_apps(ids):
    for a in ids:
        resend(f"remove {a}", lambda a=a: SDK["m1"].apps.remove(a))
    gone = wait(lambda: not any(set(pod_containers(m)) & set(ids) for m in ALL), 120, 1)
    if not gone:
        raise RuntimeError(f"containers of {ids} still there after 120 s")


def remove_large():
    """Drain and remove m4, and drop its copy of the pod image, so that the next join meets a new machine."""
    m = machines().get(LARGE)
    if m is None:
        return
    resend("drain m4", lambda: SDK["m1"].machines.drain(m["id"]))
    resend("remove m4", lambda: SDK["m1"].machines.remove(m["id"]))
    if not wait(lambda: LARGE not in machines(), 60, 1):
        raise RuntimeError("m4 still listed 60 s after its removal")
    repo = IMG.rsplit(":", 1)[0]
    ids = R.inner(LARGE, "images", "--format", "{{.ID}}", repo).split()
    for i in dict.fromkeys(ids):
        R.inner(LARGE, "image", "rm", "-f", i)
    if R.inner(LARGE, "images", "--format", "{{.ID}}", repo).split():
        raise RuntimeError("the pod image is still on m4")


def machine_sizes(m):
    res = m["resources"]
    return {k: res[k] for k in ("capacity", "allocatable")}


def mib(value):
    """A quantity of the API (``"1433Mi"``, ``"2Gi"``, bytes) in MiB."""
    if isinstance(value, (int, float)):
        return value / 2**20
    for suffix, factor in (("Ki", 1 / 1024), ("Mi", 1), ("Gi", 1024), ("Ti", 1024**2)):
        if value.endswith(suffix):
            return float(value[:-2]) * factor
    return float(value) / 2**20


# ----- one join ---------------------------------------------------------------------------------------------------

def join_cycle(tag, plan, large, small, hold_after_ready):
    """Deploy ``large`` + ``small`` on m1..m3, then join m4 and watch. The apps and m4 are left for the caller."""
    rec = {"tag": tag, "plan": plan, "load_start": load()}
    specs = {**large, **small}
    ms = machines()
    if sorted(ms) != SMALL_MACHINES or any(m["state"] != "active" for m in ms.values()):
        raise RuntimeError(f"{tag}: machines before the deploy: {[(n, m['state']) for n, m in ms.items()]}")
    rec["machines_before"] = {n: machine_sizes(m) for n, m in ms.items()}
    rec["leader"] = get("/v3/cluster/status").get("leader_id")
    cursor = last_event_id()
    rec["t_deploy"] = time.time()
    rec["deploy"] = deploy(plan["deploy_via"], [specs[a] for a in plan["order"]])
    if not rec["deploy"]["accepted"]:
        rec["apps_after_refusal"] = {a: pods_of(a) for a in specs}
        return rec

    def large_state():
        return {a: pods_of(a) for a in large}

    unplaced_samples, bad_samples = 0, []

    def sample_unplaced():
        nonlocal unplaced_samples
        state = large_state()
        unplaced_samples += 1
        if not all(len(ps) == 1 and ps[0]["machine_id"] is None and ps[0]["state"] == "pending" for ps in state.values()):
            bad_samples.append({"t": round(time.time() - rec["t_deploy"], 3), "pods": state})
        return state

    small_ids = {m["id"] for m in ms.values()}

    def small_ready():
        sample_unplaced()
        pods = {a: pods_of(a) for a in small}
        ok = all(len(ps) == 1 and ps[0]["ready"] and ps[0]["machine_id"] in small_ids for ps in pods.values())
        return pods if ok else None

    ready = wait(small_ready, 60, SAMPLE_S)
    rec["small_ready"] = bool(ready)
    rec["small_ready_s"] = round(time.time() - rec["t_deploy"], 3)
    end = time.time() + plan["settle"]
    while time.time() < end:
        sample_unplaced()
        time.sleep(SAMPLE_S)

    # the token, then the baseline, then the join
    token = R.invite(plan["join_via"], "worker")
    base_pods = {a: pods_of(a) for a in small}
    where = {n: pod_containers(n) for n in ALL}
    baseline = {}
    for a in small:
        found = [(n, alloc, cid) for n in ALL for alloc, cid in where[n].get(a, [])]
        baseline[a] = {"pods": [{"id": p["id"], "machine_id": p["machine_id"], "ready": p["ready"]} for p in base_pods[a]],
                       "containers": [{"machine": n, "alloc": alloc, "id": cid[:16], **inspect(n, cid)}
                                      for n, alloc, cid in found]}
    rec["baseline"] = baseline
    final_large = sample_unplaced()
    rec["pending_message"] = {a: ps[0]["message"] if ps else None for a, ps in final_large.items()}
    rec["unplaced_samples"] = unplaced_samples
    rec["unplaced_bad"] = bad_samples[:5]
    rec["t_baseline"] = time.time()

    # the join
    box = {}

    def join():
        t = time.time()
        rc, body = R.nca(LARGE, "join", "--peer", f"{R.ip(plan['join_via'])}:7400", "--token-stdin",
                         "--advertise", f"{R.ip(LARGE)}:7400", input=(token + "\n").encode())
        box.update(rc=rc, took_s=round(time.time() - t, 3), error=None if rc == 0 else str(body)[-200:])

    rec["load_at_join"] = load()
    thread = threading.Thread(target=join, daemon=True)
    t0 = time.time()
    thread.start()
    seen = {}
    ready_at, last_sample, max_gap, samples = None, t0, 0.0, 0
    while True:
        now = time.time()
        if ready_at is None and now - t0 >= WAIT_S:
            break
        if ready_at is not None and now >= max(ready_at + hold_after_ready, t0 + 15.0):
            break
        listed = machines()
        state = large_state()
        t = time.time()
        samples += 1
        max_gap = max(max_gap, t - last_sample)
        last_sample = t
        if LARGE in listed:
            seen.setdefault("listed_s", round(t - t0, 3))
            if listed[LARGE]["state"] == "active":
                seen.setdefault("active_s", round(t - t0, 3))
                seen.setdefault("large_machine", {"id": listed[LARGE]["id"], **machine_sizes(listed[LARGE])})
        flat = [p for ps in state.values() for p in ps]
        if len(flat) == len(large) and all(p["machine_id"] for p in flat):
            seen.setdefault("placed_s", round(t - t0, 3))
        big = seen.get("large_machine", {}).get("id")
        if ready_at is None and len(flat) == len(large) and all(p["ready"] and p["machine_id"] == big for p in flat):
            ready_at = t
            seen["ready_s"] = round(t - t0, 3)
            seen["load_at_ready"] = load()
        time.sleep(SAMPLE_S)
    thread.join(60)
    rec["join"] = {"via": plan["join_via"], "t0": t0, **box, **seen, "samples": samples,
                   "longest_sample_gap_s": round(max_gap, 3)}

    # the end of the window
    after_pods = {a: pods_of(a) for a in small}
    where = {n: pod_containers(n) for n in ALL}
    after = {}
    for a in small:
        found = [(n, alloc, cid) for n in ALL for alloc, cid in where[n].get(a, [])]
        after[a] = {"pods": [{"id": p["id"], "machine_id": p["machine_id"], "ready": p["ready"]} for p in after_pods[a]],
                    "containers": [{"machine": n, "alloc": alloc, "id": cid[:16], **inspect(n, cid)}
                                   for n, alloc, cid in found]}
    rec["after"] = after
    rec["large_after"] = large_state()
    rec["large_containers"] = {a: [{"machine": n, "id": cid[:16], **inspect(n, cid)}
                                   for n in ALL for _, cid in where[n].get(a, [])] for a in large}
    rec["t_end"] = time.time()
    rec["window_s"] = round(rec["t_end"] - t0, 3)
    time.sleep(1)  # the event streams
    mine = [e for e in docker_events() if e[3] in specs and e[1] >= rec["t_deploy"]]
    rec["docker_events"] = [[m, round(t - t0, 3), act, a, cid] for m, t, act, a, _, cid in mine]
    small_in_window = [e for e in mine if e[3] in small and rec["t_baseline"] <= e[1] <= rec["t_end"]]
    rec["small_events_in_window"] = [[m, round(t - t0, 3), act, a, cid] for m, t, act, a, _, cid in small_in_window]
    created_small = {e[3] for e in mine if e[2] == "create" and e[3] in small and e[1] < rec["t_baseline"]}
    created_large = {e[3] for e in mine if e[2] == "create" and e[3] in large and e[0] == LARGE and e[1] >= t0}
    rec["events_seen"] = created_small == set(small) and created_large == set(large)
    rec["cluster_events"] = [
        {"id": e["id"], "type": e["type"], "timestamp": e.get("timestamp"),
         "app_id": e.get("app_id") or (e.get("data") or {}).get("app_id"),
         "machine_id": e.get("machine_id") or (e.get("data") or {}).get("machine_id")}
        for e in events_after(cursor)]
    rec["load_end"] = load()

    moved = {a: {"before": baseline[a], "after": after[a]} for a in small
             if not (len(baseline[a]["pods"]) == 1 and len(baseline[a]["containers"]) == 1
                     and baseline[a] == after[a] and after[a]["pods"][0]["ready"])}
    j = rec["join"]
    rec["ok"] = {
        "accepted": rec["deploy"]["accepted"],
        "pending": not bad_samples,
        "small_ready": rec["small_ready"],
        "ready_30s": j.get("rc") == 0 and j.get("ready_s") is not None and j["ready_s"] <= BOUND_S,
        "no_move": not moved and not small_in_window,
        "events_seen": rec["events_seen"],
    }
    rec["moved"] = moved
    return rec


def summary(r):
    if not r["deploy"]["accepted"]:
        return f"{r['tag']}: deploy via {r['plan']['deploy_via']} REFUSED {r['deploy']['error']}: {r['deploy']['message']}"
    j = r["join"]
    machine_of = {a: sorted(c["machine"] for c in v["containers"]) for a, v in r["baseline"].items()}
    return (f"{r['tag']}: deploy via {r['plan']['deploy_via']} accepted; small on {sorted(sum(machine_of.values(), []))}; "
            f"join via {j['via']} rc {j.get('rc')} took {j.get('took_s')} s; m4 active {j.get('active_s')} s, placed "
            f"{j.get('placed_s')} s, ready {j.get('ready_s')} s from the join command; window {r['window_s']} s; "
            f"small events in window {len(r['small_events_in_window'])}; failed "
            f"{[k for k, v in r['ok'].items() if not v]}; load at join {r['load_at_join']}")


def dump(name, value):
    with gzip.open(os.path.join(OUT, name), "wt") as f:
        json.dump(value, f, separators=(",", ":"))


# ----- the parts ----------------------------------------------------------------------------------------------

def sizes_check(sizes, volume=False, joined=None):
    rows = {n: s for n, s in sizes.items()}
    cpu = [r["allocatable"]["cpu"] for r in rows.values()]
    mem = [mib(r["allocatable"]["memory"]) for r in rows.values()]
    disk = [mib(r["allocatable"]["disk"]) for r in rows.values()]
    cap = [mib(r["capacity"]["memory"]) for r in rows.values()]
    ok = len(rows) == 3 and max(cpu) < BIG_CPU and max(mem) < BIG_MEM_MIB and max(cap) < BIG_MEM_MIB
    if volume:
        ok = ok and max(disk) < VOLUME_GIB * 1024
    if joined is not None:
        a = joined["allocatable"]
        ok = ok and a["cpu"] >= BIG_CPU + 0.1 and mib(a["memory"]) >= BIG_MEM_MIB + 32
        if volume:
            ok = ok and mib(a["disk"]) >= VOLUME_GIB * 1024
    return ok


def seed_plan(seed):
    rng = random.Random(f"edge020-{seed}")
    smalls = [{"cpu": rng.choice([0.05, 0.1, 0.15, 0.2]), "mem_mib": rng.choice([32, 64, 96, 128])} for _ in range(6)]
    order = [f"s{seed}-cpu", f"s{seed}-mem"] + [f"s{seed}-a{i}" for i in range(1, 7)]
    rng.shuffle(order)
    return {"seed": seed, "small": smalls, "order": order, "deploy_via": rng.choice(SMALL_MACHINES),
            "settle": round(rng.uniform(0, 10), 2), "join_via": rng.choice(SMALL_MACHINES)}


def part_seeds():
    seeds = [int(s) for s in os.environ.get("EDGE020_SEEDS", ",".join(map(str, range(50)))).split(",")]
    recs, broken = [], []
    for seed in seeds:
        tag = f"s{seed}"
        plan = seed_plan(seed)
        large = {f"{tag}-cpu": app(f"{tag}-cpu", BIG_CPU, 32), f"{tag}-mem": app(f"{tag}-mem", 0.1, BIG_MEM_MIB)}
        small = {f"{tag}-a{i}": app(f"{tag}-a{i}", s["cpu"], s["mem_mib"]) for i, s in enumerate(plan["small"], 1)}
        try:
            rec = join_cycle(tag, plan, large, small, 120.0 if seed == 49 else 10.0)
            recs.append(rec)
            say(summary(rec))
            dump("seeds.json.gz", recs)
            if rec["deploy"]["accepted"]:
                remove_apps([*large, *small])
                remove_large()
        except Exception:  # noqa: BLE001
            broken.append(f"{tag}: {traceback.format_exc()[-1500:]}")
            say(f"stopped by an error at {broken[-1]}")
            if len(broken) >= 3:
                break
            try:
                remove_apps([*large, *small])
                remove_large()
            except Exception:  # noqa: BLE001
                say(f"cleanup after {tag} failed: {traceback.format_exc()[-800:]}")
                break
    dump("seeds.json.gz", recs)
    n = len(seeds)
    acc = [r for r in recs if r["deploy"]["accepted"]]
    check("accepted", len(acc) == n and len(recs) == n,
          f"{len(acc)} of {len(recs)} deploys of 8 apps accepted (seeds expected {n}); refused "
          f"{[(r['tag'], r['deploy']['error']) for r in recs if not r['deploy']['accepted']][:3]}")
    if acc:
        sizes = acc[0]["machines_before"]
        joined = acc[0]["join"].get("large_machine")
        check("sizes", all(sizes_check(r["machines_before"], joined=r["join"].get("large_machine")) for r in acc),
              f"small {json.dumps(sizes)}; joined {json.dumps(joined)}")
    for key in ("pending", "small_ready", "ready_30s", "no_move", "events_seen"):
        bad = [r["tag"] for r in acc if not r["ok"][key]]
        check(key, len(acc) == n and not bad, f"{len(acc) - len(bad)} of {len(acc)} seeds (expected {n}); failed {bad}")
    if acc:
        for field in ("ready_s", "active_s", "placed_s", "took_s"):
            values = sorted(r["join"][field] for r in acc if r["join"].get(field) is not None)
            if values:
                say(f"{field}: n={len(values)} min {values[0]} median {values[len(values) // 2]} max {values[-1]}")
        after = sorted(round(r["join"]["ready_s"] - r["join"]["active_s"], 3) for r in acc
                       if r["join"].get("ready_s") is not None and r["join"].get("active_s") is not None)
        if after:
            say(f"ready after first active: min {after[0]} median {after[len(after) // 2]} max {after[-1]}")
    check("no_error", not broken, f"{len(broken)} seeds stopped by an error of the check or the cluster")


def part_live():
    ms = machines()
    sizes = {n: machine_sizes(m) for n, m in ms.items()}
    say(f"machines {json.dumps(sizes)}")
    rec = {"sizes": sizes}
    check("sizes", sorted(ms) == SMALL_MACHINES and sizes_check(sizes, volume=True), f"3 machines {json.dumps(sizes)}")

    rec["live"] = deploy("m1", [app("live-mem", 0.1, BIG_MEM_MIB)])
    check("live_accepted", rec["live"]["accepted"], f"apps.deploy of an app asking {BIG_MEM_MIB} MiB: {rec['live']}")
    samples, end = [], time.time() + 15
    while time.time() < end:
        samples.append(pods_of("live-mem"))
        time.sleep(SAMPLE_S)
    rec["live_pods"] = samples[-1]
    check("live_pending", rec["live"]["accepted"] and all(
        len(s) == 1 and s[0]["machine_id"] is None and s[0]["state"] == "pending" for s in samples),
        f"{len(samples)} samples over 15 s; last {[(p['state'], p['machine_id'], p['message']) for p in samples[-1]]}")

    # SPEC: capacity is never a reason to refuse. Fill the cluster, then deploy more.
    rec["fill"] = deploy("m2", [app("live-fill", 0.5, 32, scale=20)])
    wait(lambda: any(p["machine_id"] is None for p in pods_of("live-fill"))
         and sum(p["ready"] for p in pods_of("live-fill")) >= 6, 60)
    fill = pods_of("live-fill")
    rec["fill_pods"] = {"ready": sum(p["ready"] for p in fill), "no_machine": sum(p["machine_id"] is None for p in fill)}
    rec["more"] = deploy("m3", [app("live-more", 0.5, 32)])
    rec["cpu"] = deploy("m1", [app("live-cpu", BIG_CPU, 32)])
    time.sleep(3)
    rec["more_pods"] = pods_of("live-more")
    rec["cpu_pods"] = pods_of("live-cpu")
    free = {n: m["resources"].get("available") for n, m in machines().items()}
    rec["available_when_full"] = free
    check("full_accepted", rec["fill"]["accepted"] and rec["more"]["accepted"] and rec["cpu"]["accepted"]
          and rec["fill_pods"]["no_machine"] > 0,
          f"20 x 0.5 CPU: {rec['fill_pods']}; available {json.dumps(free)}; one more app {rec['more']} "
          f"{[(p['state'], p['message']) for p in rec['more_pods']]}; 8 CPU app {rec['cpu']} "
          f"{[(p['state'], p['message']) for p in rec['cpu_pods']]}")
    dump("live.json.gz", rec)
    remove_apps([a for a in ("live-mem", "live-fill", "live-more", "live-cpu") if pods_of(a)])


def part_disk():
    plan = {"deploy_via": "m2", "join_via": "m3", "settle": 10.0, "order": ["disk-big", "disk-a", "disk-b"]}
    large = {"disk-big": app("disk-big", 0.1, 32, volume=True)}
    small = {"disk-a": app("disk-a", 0.1, 32), "disk-b": app("disk-b", 0.1, 32)}
    rec = join_cycle("disk", plan, large, small, 10.0)
    dump("disk.json.gz", rec)
    say(summary(rec))
    if not rec["deploy"]["accepted"]:
        check("disk_accepted", False, f"{rec['deploy']}")
        return
    check("disk_accepted", True, f"local volume of {VOLUME_GIB} GiB: {rec['deploy']}")
    check("sizes", sizes_check(rec["machines_before"], volume=True, joined=rec["join"].get("large_machine")),
          f"{json.dumps(rec['machines_before'])}; joined {json.dumps(rec['join'].get('large_machine'))}")
    check("disk_pending", rec["ok"]["pending"], f"{rec['unplaced_samples']} samples; message {rec['pending_message']}")
    check("disk_ready_30s", rec["ok"]["ready_30s"], f"ready {rec['join'].get('ready_s')} s from the join command")
    check("disk_no_move", rec["ok"]["no_move"], f"small events in the window {rec['small_events_in_window']}")
    remove_apps([*large, *small])
    remove_large()


def main():
    commit = subprocess.run(["git", "-C", HERE, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    say(f"part {PART}; commit {commit}; load {load()}")
    watch_docker()
    time.sleep(1)
    try:
        {"live": part_live, "seeds": part_seeds, "disk": part_disk}[PART]()
    except Exception:  # noqa: BLE001
        say(traceback.format_exc()[-2000:])
        check("no_error", False, "the part stopped by an error")
    finally:
        for p in PROCS:
            p.terminate()
    say(f"retries for a cluster without a leader or an unavailable answer: {len(RETRIES)}; load {load()}")
    with open(os.path.join(OUT, "checks.json"), "w") as f:
        json.dump({"results": RESULTS, "retries": RETRIES}, f, indent=1)
    with open(os.path.join(OUT, "checks.txt"), "w") as f:
        for r in RESULTS:
            f.write(f"{'PASS' if r['ok'] else 'FAIL'} {r['id']}: {r['detail']} [load {r['load']}]\n")
        f.write(f"retries {len(RETRIES)}\n")
    for name in ALL:
        path = os.path.join(OUT, f"docker-events-{name}.jsonl")
        if os.path.exists(path):
            with open(path, "rb") as src, gzip.open(path + ".gz", "wb") as dst:
                dst.write(src.read())
            os.remove(path)
    sys.exit(0 if RESULTS and all(r["ok"] for r in RESULTS) else 1)


main()
