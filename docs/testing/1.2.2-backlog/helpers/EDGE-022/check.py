#!/usr/bin/env python3
"""EDGE-022 on a live fleet (host side): a machine whose pod block has no free address takes no pod.

    check.py OUT_DIR [--seeds 1-50] [--no-live] [--reuse]

Run it after ``fleet.sh up`` with FLEET_SIZE=3 (``run.sh`` does that). Without ``--reuse`` the check initialises the cluster
itself: ``nca init --machine-prefix 29`` on m1, m2 and m3 join as controllers. A /29 block holds 8 addresses: network,
bridge gateway, 5 pod addresses, broadcast; so 3 machines hold at most 15 pods.

Part L ("live cluster of 3 VMs at /29", run first, on the fresh cluster): the sequence of one seed, read from the container
runtime's network inspection, then two cases of the specification's last sentence on a full cluster: a rolling update with no
free address, and a scheduled (cron) run and a handler run that find no free address.

Part S ("simulated cluster, 50 seeds", run on the same live fleet): per seed, from an empty cluster,
  1. fill: deploy app e22 (0.001 CPU) with scale 1, 2, 3 ... until one pod stays pending;
  2. down: redeploy with that scale minus two;
  3. roll: redeploy with the same scale and a changed environment value, and follow the rolling update.
The app reserves 0.001 CPU and has ``max_cpu=0.01``: without a maximum the daemon uses the reservation as the hard cap, and a
cap under 0.01 CPU is a CFS quota under the kernel's 1 ms minimum, so no container starts (the probe at the end of part L
observes exactly that).

The seed draws the controller that takes each request and the pause between requests.

Readings are from three places: ``GET /v3/apps/e22/pods`` (addresses and states), ``docker network inspect nca`` on each
machine (the runtime), and the committed events ``pod.scheduled`` / ``pod.stopped`` (the order of allocation and release).

Everything is written to OUT_DIR: ``check.log``, ``results.json`` (every check with its values), ``seeds/<n>.json``. The admin
key stays under $LIVE_WORK and is never printed or stored elsewhere.
"""
import ipaddress
import json
import os
import random
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
ARGS = sys.argv[2:]
SEEDS = list(range(1, 51))
for i, a in enumerate(ARGS):
    if a == "--seeds":
        lo, _, hi = ARGS[i + 1].partition("-")
        SEEDS = list(range(int(lo), int(hi or lo) + 1))
LIVE = "--no-live" not in ARGS
REUSE = "--reuse" in ARGS
os.makedirs(os.path.join(OUT, "seeds"), exist_ok=True)

MACHINES = ["m1", "m2", "m3"]
APP = "e22"
IMG = f"{R.REGISTRY}/live/busybox:stable"
PER_BLOCK = 5            # pod addresses of a /29: 8 - network - gateway - broadcast
FULL = PER_BLOCK * 3     # 15
MAX_SCALE = 20           # the fill stops here if nothing has stayed pending
PLACE_TIMEOUT = 60       # s for a scale step to have every pod placed and running
STAYS = 10               # s a pod must be pending, without a break, to "stay pending"
ROLL_TIMEOUT = 600       # s for a rolling update to complete

RESULTS = []
LOG = open(os.path.join(OUT, "check.log"), "a")
POOL = ThreadPoolExecutor(max_workers=8)


def say(text):
    line = f"{time.strftime('%H:%M:%S')} {text}"
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def check(part, seed, name, ok, value=""):
    RESULTS.append({"part": part, "seed": seed, "name": name, "ok": bool(ok), "value": value})
    if not ok:
        say(f"FAIL {part} seed {seed}: {name}: {json.dumps(value, default=str)[:600]}")
    return bool(ok)


def uptime():
    return os.popen("uptime").read().strip()


# ---- readings ---------------------------------------------------------------------------------------------------

class Cluster:
    def __init__(self, key):
        self.apis = {m: R.Api(R.ip(m), key) for m in MACHINES}
        self.cursor = 0

    def api(self):
        return self.apis["m1"]


def net(m):
    """``docker network inspect nca`` on machine ``m``: subnet, gateway and the addresses of the containers on it."""
    rc, out, err = R.mx(m, "docker", "network", "inspect", "nca")
    if rc:
        raise RuntimeError(f"{m}: network inspect exited {rc}: {err.decode(errors='replace')[:200]}")
    d = json.loads(out)[0]
    conf = d["IPAM"]["Config"][0]
    cont = sorted((c["Name"], c["IPv4Address"].split("/")[0]) for c in (d.get("Containers") or {}).values())
    return {"subnet": conf["Subnet"], "gateway": conf.get("Gateway"), "containers": cont}


def nets():
    return dict(zip(MACHINES, POOL.map(net, MACHINES)))


def pods(cl, app=APP):
    st, body = cl.api().call("GET", f"/v3/apps/{app}/pods")
    if st == 404:
        return []
    if st != 200:
        raise RuntimeError(f"pods of {app}: {st} {str(body)[:200]}")
    return [{"id": p["id"], "machine": p["machine_id"], "addr": (p["addresses"] or [None])[0], "n_addr": len(p["addresses"] or []),
             "status": p["state"], "ready": p["ready"], "gen": p["generation"], "message": p.get("message")} for p in body["items"]]


def placed(ps):
    return [p for p in ps if p["machine"]]


def unplaced(ps):
    return [p for p in ps if not p["machine"]]


def pod_hosts(subnet):
    """The addresses a pod may take in a block: not the network, broadcast or gateway (first host) address."""
    return {str(h) for h in list(ipaddress.ip_network(subnet).hosts())[1:]}


def new_events(cl):
    """Every committed pod event after the last one read, oldest first."""
    out, token = [], None
    while True:
        params = {"types": "pod.scheduled,pod.stopped,pod.failed", "limit": 1000}
        if cl.cursor:
            params["cursor"] = cl.cursor  # none: from the oldest event still kept
        if token:
            params["page_token"] = token
        body = cl.api().get("/v3/events", params)
        out += body["items"]
        token = body.get("next_page_token")
        if not token:
            break
    if out:
        cl.cursor = out[-1]["id"]
    return [{"seq": e["id"], "type": e["type"], "pod": e["data"].get("pod_id"), "app": e["data"].get("app_id"),
             "machine": e["data"].get("machine_id"), "gen": e["data"].get("generation")} for e in out]


def machine_room(cl):
    """What each machine has left, as the API reports it."""
    out = {}
    for m in cl.api().items("/v3/machines"):
        out[m["id"]] = {k: m["resources"][k] for k in ("allocatable", "allocated", "available")}
    return out


# ---- writes -----------------------------------------------------------------------------------------------------

def app_spec(scale, seed_tag, rev):
    return {"kind": "app", "spec": dict(SPEC, scale=scale, env={"SEED": seed_tag, "REV": str(rev)})}


def deploy(cl, resources, via="m1"):
    st, body = cl.apis[via].call("POST", "/v3/deploy", body={"resources": resources}, timeout=60)
    if st not in (200, 201, 202):
        raise RuntimeError(f"deploy via {via}: {st} {str(body)[:300]}")
    return body


def delete(cl, path, via="m1"):
    st, body = cl.apis[via].call("DELETE", path, timeout=60)
    if st not in (200, 204, 404):
        raise RuntimeError(f"DELETE {path}: {st} {str(body)[:300]}")


def empty_cluster(cl, apps=(APP, "tick"), timeout=180):
    for app in apps:
        delete(cl, f"/v3/apps/{app}")

    def gone():
        if pods(cl):
            return False
        return all(not n["containers"] for n in nets().values())
    return R.wait_until("empty cluster", gone, timeout, 1, say)


# ---- steps ------------------------------------------------------------------------------------------------------

def settle(cl, want, timeout=PLACE_TIMEOUT):
    """Wait until the app has exactly ``want`` pods, all placed, running or ready, and the runtime shows ``want`` containers
    at their addresses; or until a pod has been without a machine for STAYS seconds. Returns (kind, pods, networks)."""
    end = time.time() + timeout
    pending_since = None
    ps, ns = [], {}
    while time.time() < end:
        ps = pods(cl)
        if unplaced(ps):
            pending_since = pending_since or time.time()
        else:
            pending_since = None
        up = [p for p in placed(ps) if p["status"] in ("running", "ready")]
        if len(up) == len(placed(ps)):
            ns = nets()
            runtime = sorted(a for n in ns.values() for _, a in n["containers"])
            agree = runtime == sorted(p["addr"] or "" for p in placed(ps))
            if agree and pending_since is None and len(up) == want == len(ps):
                return "placed", ps, ns
            if agree and pending_since and time.time() - pending_since >= STAYS:
                return "pending", ps, ns
        time.sleep(0.5)
    return "timeout", ps, ns or nets()


def snapshot_checks(part, seed, label, ps, ns):
    """The pods of each machine as the runtime and the API give them, against the block's addresses."""
    by_id = {int(m[1:]): m for m in MACHINES}
    out = {}
    all_addr = []
    for m in MACHINES:
        n = ns[m]
        runtime = sorted((a for _, a in n["containers"]), key=ipaddress.ip_address)
        api = sorted((p["addr"] for p in placed(ps) if by_id.get(int(p["machine"])) == m), key=ipaddress.ip_address)
        hosts = pod_hosts(n["subnet"])
        net_ = ipaddress.ip_network(n["subnet"])
        out[m] = {"subnet": n["subnet"], "gateway": n["gateway"], "runtime": runtime, "api": api}
        all_addr += runtime
        check(part, seed, f"{label}: the block is a /29 and its gateway the first host, on {m}",
              net_.prefixlen == 29 and n["gateway"] == str(net_[1]), (n["subnet"], n["gateway"]))
        check(part, seed, f"{label}: no address of {m} is its block's network, broadcast or gateway address",
              set(runtime) <= hosts and set(api) <= hosts, (runtime, api))
        check(part, seed, f"{label}: runtime and API give the same addresses on {m}", runtime == api, (runtime, api))
    check(part, seed, f"{label}: all addresses of the cluster are distinct", len(all_addr) == len(set(all_addr)), sorted(all_addr))
    check(part, seed, f"{label}: every placed pod has exactly one address", all(p["n_addr"] == 1 for p in placed(ps)),
          [p["n_addr"] for p in placed(ps)])
    return out


def seed_addresses(known, ps):
    for p in placed(ps):
        if p["addr"]:
            prev = known.setdefault(p["id"], (int(p["machine"]), p["addr"]))
            if prev != (int(p["machine"]), p["addr"]):
                known.setdefault("__changed__", []).append((p["id"], prev, p["addr"]))


def fill(cl, part, seed, rng, tag, known):
    """Scale raised by one until a pod stays pending. Returns (record, pending scale or None)."""
    steps = []
    for scale in range(1, MAX_SCALE + 1):
        via = rng.choice(MACHINES)
        time.sleep(rng.random())
        deploy(cl, [app_spec(scale, tag, 1)], via)
        t0 = time.time()
        kind, ps, ns = settle(cl, scale)
        seed_addresses(known, ps)
        steps.append({"scale": scale, "via": via, "result": kind, "placed": len(placed(ps)), "pending": len(unplaced(ps)),
                      "s": round(time.time() - t0, 1), "gens": sorted({p["gen"] for p in ps})})
        if kind == "placed":
            continue
        rec = {"steps": steps, "scale": scale, "result": kind}
        check(part, seed, "fill: a pod stays pending (the step ended with a pending pod, not a timeout)", kind == "pending", kind)
        check(part, seed, f"fill: the first scale with a pending pod is {FULL + 1}", scale == FULL + 1, scale)
        check(part, seed, f"fill: at that moment {FULL} pods are placed and exactly 1 is pending",
              len(placed(ps)) == FULL and len(unplaced(ps)) == 1, (len(placed(ps)), len(unplaced(ps))))
        rec["pending_pod"] = [{k: p[k] for k in ("machine", "addr", "n_addr", "status", "message")} for p in unplaced(ps)]
        check(part, seed, "fill: the pending pod has no machine and no address",
              bool(unplaced(ps)) and all(p["n_addr"] == 0 and p["status"] == "pending" for p in unplaced(ps)), rec["pending_pod"])
        rec["machines"] = snapshot_checks(part, seed, "fill", ps, ns)
        for m, v in rec["machines"].items():
            check(part, seed, f"fill: the pods on {m} hold every address of its block but network, broadcast and gateway",
                  set(v["runtime"]) == pod_hosts(v["subnet"]) and len(v["runtime"]) == PER_BLOCK, (v["subnet"], v["runtime"]))
        rec["room"] = machine_room(cl)
        free = [(r.get("available") or {}) for r in rec["room"].values()]
        check(part, seed, "fill: every machine still has free CPU and memory for the pending pod",
              len(free) == 3 and all((f.get("cpu") or 0) >= 0.001 and bytes_of(f.get("memory")) >= 16 << 20 for f in free),
              rec["room"])
        return rec, scale
    check(part, seed, f"fill: a pod stays pending at or before scale {MAX_SCALE}", False, steps[-1])
    return {"steps": steps}, None


def bytes_of(value):
    if isinstance(value, (int, float)):
        return value
    units = {"Ki": 1 << 10, "Mi": 1 << 20, "Gi": 1 << 30, "Ti": 1 << 40}
    for suffix, mult in units.items():
        if str(value).endswith(suffix):
            return float(str(value)[:-2]) * mult
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0


def down(cl, part, seed, rng, tag, scale, known):
    via = rng.choice(MACHINES)
    time.sleep(rng.random())
    deploy(cl, [app_spec(scale, tag, 1)], via)
    t0 = time.time()
    kind, ps, ns = settle(cl, scale)
    seed_addresses(known, ps)
    check(part, seed, "down: with the scale two lower, no pod is pending", kind == "placed" and not unplaced(ps),
          (kind, len(placed(ps)), len(unplaced(ps))))
    check(part, seed, f"down: {scale} pods are placed", len(placed(ps)) == scale, len(placed(ps)))
    return {"scale": scale, "via": via, "result": kind, "s": round(time.time() - t0, 1),
            "machines": snapshot_checks(part, seed, "down", ps, ns)}


class Sampler(threading.Thread):
    """Pods of the app and the three networks, about twice a second, while a rolling update runs."""

    def __init__(self, cl):
        super().__init__(daemon=True)
        self.cl, self.samples, self.errors, self.done = cl, [], [], threading.Event()

    def run(self):
        while not self.done.is_set():
            try:
                t = time.time()
                ps = pods(self.cl)
                self.samples.append((t, ps, nets()))
            except Exception as e:  # noqa: BLE001
                self.errors.append(repr(e)[:200])
            self.done.wait(0.3)


def deployment_state(cl, dep):
    st, body = cl.api().call("GET", f"/v3/deployments/{dep}")
    return body.get("status", body.get("state")) if st == 200 else f"http {st}"


def roll(cl, part, seed, rng, tag, scale, known, rev=2, label="roll"):
    """A rolling update at ``scale``: every pod is replaced; follow it until the deployment ends."""
    before = {p["id"] for p in placed(pods(cl))}
    old_gen = max(p["gen"] for p in pods(cl))
    via = rng.choice(MACHINES)
    sampler = Sampler(cl)
    sampler.start()
    t0 = time.time()
    body = deploy(cl, [app_spec(scale, tag, rev)], via)
    dep = body.get("id")
    state = None
    while time.time() - t0 < ROLL_TIMEOUT:
        state = deployment_state(cl, dep)
        if state in ("ready", "failed", "superseded", "stopped", "timeout"):
            break
        time.sleep(1)
    kind, ps, ns = settle(cl, scale)
    sampler.done.set()
    sampler.join(timeout=60)
    took = round(time.time() - t0, 1)
    for _, sp, _ in sampler.samples:
        seed_addresses(known, sp)
    seed_addresses(known, ps)
    new = [p for p in placed(ps) if p["gen"] > old_gen]
    check(part, seed, f"{label}: the rolling update completes (deployment ready)", state == "ready", (state, took))
    check(part, seed, f"{label}: after it {scale} pods of the new generation are placed, none pending, none of the old left",
          kind == "placed" and len(new) == scale == len(ps) and not ({p["id"] for p in ps} & before),
          (kind, len(new), len(ps), len({p["id"] for p in ps} & before)))
    bad_dup, bad_host, bad_count, max_listed, max_pending = [], [], [], 0, 0
    for t, sp, sn in sampler.samples:
        api_addr = [p["addr"] for p in placed(sp) if p["addr"]]
        run_addr = [a for n in sn.values() for _, a in n["containers"]]
        if len(api_addr) != len(set(api_addr)) or len(run_addr) != len(set(run_addr)):
            bad_dup.append((round(t - t0, 1), sorted(api_addr), sorted(run_addr)))
        for n in sn.values():
            have = [a for _, a in n["containers"]]
            if not set(have) <= pod_hosts(n["subnet"]):
                bad_host.append((round(t - t0, 1), n["subnet"], have))
            if len(have) > PER_BLOCK:
                bad_count.append((round(t - t0, 1), n["subnet"], have))
        max_listed = max(max_listed, len(placed(sp)))
        max_pending = max(max_pending, len(unplaced(sp)))
    check(part, seed, f"{label}: no sample shows two pods on one address", not bad_dup, bad_dup[:3])
    check(part, seed, f"{label}: no sample shows a pod on a network, broadcast or gateway address", not bad_host, bad_host[:3])
    check(part, seed, f"{label}: no sample shows more than {PER_BLOCK} pods on a machine", not bad_count, bad_count[:3])
    check(part, seed, f"{label}: the sampler read without errors and at least {scale} times",
          not sampler.errors and len(sampler.samples) >= scale, (len(sampler.samples), sampler.errors[:2]))
    return {"scale": scale, "via": via, "deployment": state, "s": took, "samples": len(sampler.samples),
            "old_generation": old_gen, "max_listed_placed": max_listed, "max_pending_in_a_sample": max_pending,
            "machines": snapshot_checks(part, seed, label, ps, ns)}


def occupancy(part, seed, events, known, roll_gen, subnets, roll_scale):
    """Walk the committed events of the seed in order: every ``pod.scheduled`` must take an address of its machine's block
    that no other pod holds (held = scheduled and not yet stopped)."""
    held = {}          # (machine, addr) -> pod
    released = {}      # (machine, addr) -> (seq of pod.stopped, pod)
    holder = {}        # pod -> (machine, addr)
    conflicts, unknown, over, outside = [], [], [], []
    surges = []
    failed = [e for e in events if e["type"] == "pod.failed"]
    for e in events:
        if e["app"] != APP:
            continue
        if e["type"] == "pod.scheduled":
            if e["pod"] not in known:
                unknown.append(e)
                continue
            m, addr = known[e["pod"]]
            on_machine = sum(1 for k in held if k[0] == m)
            if (m, addr) in held:
                conflicts.append({"seq": e["seq"], "pod": e["pod"], "machine": m, "addr": addr, "held_by": held[(m, addr)]})
            if on_machine >= PER_BLOCK:
                over.append({"seq": e["seq"], "pod": e["pod"], "machine": m, "held_before": on_machine})
            if addr not in pod_hosts(subnets[m]):
                outside.append((e["pod"], addr, subnets[m]))
            if roll_gen is not None and e["gen"] > roll_gen:
                prev = released.get((m, addr))
                surges.append({"seq": e["seq"], "pod": e["pod"], "machine": m, "addr": addr, "was_free": (m, addr) not in held,
                               "free_addresses_before": FULL - len(held), "last_released_at_seq": prev[0] if prev else None,
                               "last_released_by": prev[1] if prev else None})
            held[(m, addr)] = e["pod"]
            holder[e["pod"]] = (m, addr)
        elif e["type"] == "pod.stopped" and e["pod"] in holder:
            key = holder.pop(e["pod"])
            if held.get(key) == e["pod"]:
                del held[key]
                released[key] = (e["seq"], e["pod"])
    check(part, seed, "events: the address of every scheduled pod was read", not unknown, unknown[:3])
    check(part, seed, "events: no pod was given an address another pod still held", not conflicts, conflicts[:3])
    check(part, seed, f"events: no machine ever held more than {PER_BLOCK} pods", not over, over[:3])
    check(part, seed, "events: every pod's address is a pod address of its machine's block", not outside, outside[:3])
    check(part, seed, "events: no pod failed", not failed, failed[:3])
    check(part, seed, "events: no pod changed its address", not known.get("__changed__"), known.get("__changed__"))
    if roll_gen is not None:
        check(part, seed, f"roll: {roll_scale} surge pods were scheduled, each on an address free at that commit",
              len(surges) == roll_scale and all(s["was_free"] for s in surges),
              (len(surges), [s for s in surges if not s["was_free"]][:3]))
    reused = [s for s in surges if s["last_released_at_seq"] is not None]
    return {"surges": surges, "surges_on_an_address_released_earlier_in_the_seed": len(reused),
            "surges_with_one_free_address": sum(1 for s in surges if s["free_addresses_before"] == 1)}


def one_seed(cl, part, seed, rng, tag):
    obs = {"seed": seed, "uptime_start": uptime()}
    t0 = time.time()
    check(part, seed, "start: the cluster is empty", empty_cluster(cl), "")
    new_events(cl)
    subnets = {int(m[1:]): n["subnet"] for m, n in nets().items()}
    known = {}
    obs["fill"], pend = fill(cl, part, seed, rng, tag, known)
    roll_gen = None
    target = (pend if pend is not None else FULL + 1) - 2
    if pend is not None:
        obs["down"] = down(cl, part, seed, rng, tag, target, known)
        obs["roll"] = roll(cl, part, seed, rng, tag, target, known)
        roll_gen = obs["roll"]["old_generation"]
    events = new_events(cl)
    obs["events"] = occupancy(part, seed, events, known, roll_gen, subnets, target)
    obs["event_count"] = len(events)
    obs["s"] = round(time.time() - t0, 1)
    obs["uptime_end"] = uptime()
    return obs, known, subnets


# ---- the two cases of the specification's last sentence, on a full cluster --------------------------------------

def runs_of(cl, job):
    st, body = cl.api().call("GET", f"/v3/runs?job_id={job}")
    if st != 200:
        raise RuntimeError(f"runs of {job}: {st} {str(body)[:200]}")
    return [{"id": r["id"], "state": r.get("state", r.get("status")), "raw": r} for r in body["items"]]


def job_spec(job_id, **extra):
    spec = {"id": job_id, "image": IMG, "command": ["sh", "-c", "trap 'exit 0' TERM; sleep 600 & wait"],
            "reserved_cpu": 0.001, "max_cpu": 0.01, "reserved_memory": SPEC["reserved_memory"],
            "stop_timeout": SPEC["stop_timeout"]}
    spec.update(JOB_BASE)
    spec.update(extra)
    return {"kind": "job", "spec": spec}


def no_max_cpu_case(cl):
    """The record's app as written without ``max_cpu``: does a pod of it start?"""
    check("L", "L", "probe: the cluster is empty", empty_cluster(cl, apps=(APP, "tick", "cap")), "")
    deploy(cl, [{"kind": "app", "spec": dict(SPEC, id="cap", scale=1, max_cpu=None)}])
    seen = []
    t0 = time.time()
    while time.time() - t0 < 30:
        seen = pods(cl, "cap")
        if seen and seen[0]["status"] in ("running", "ready", "failed"):
            break
        time.sleep(1)
    out = {"spec": {"reserved_cpu": SPEC["reserved_cpu"], "max_cpu": None}, "pods": seen, "s": round(time.time() - t0, 1)}
    check("L", "L", "probe: a pod reserving 0.001 CPU with no max_cpu starts",
          bool(seen) and seen[0]["status"] in ("running", "ready"), [(p["status"], p["message"]) for p in seen])
    delete(cl, "/v3/apps/cap")
    return out


def full_rolling_case(cl, part, rng, tag):
    """A rolling update when no address is free: the surge pod has to wait and no old pod goes first."""
    out = {}
    deploy(cl, [app_spec(FULL, tag, 2)])
    kind, ps, ns = settle(cl, FULL)
    check(part, "L", "full-roll: 15 pods placed, no address free", kind == "placed", (kind, len(ps)))
    ids = sorted(p["id"] for p in ps)
    body = deploy(cl, [app_spec(FULL, tag, 3)])
    t0 = time.time()
    seen = []
    while time.time() - t0 < 30:
        ps = pods(cl)
        n = nets()
        seen.append((round(time.time() - t0, 1), len(placed(ps)), len(unplaced(ps)), sorted(p["id"] for p in placed(ps)) == ids,
                     all(p["status"] in ("running", "ready") for p in placed(ps)),
                     sum(len(v["containers"]) for v in n.values())))
        time.sleep(2)
    out["samples"] = seen
    out["deployment_after_30s"] = deployment_state(cl, body.get("id"))
    out["pending_pod"] = [{k: p[k] for k in ("status", "message", "n_addr", "gen")} for p in unplaced(pods(cl))]
    check(part, "L", "full-roll: for 30 s the surge pod stays pending with no address and no old pod is stopped",
          all(s[1] == FULL and s[2] == 1 and s[3] and s[4] and s[5] == FULL for s in seen), seen)
    check(part, "L", "full-roll: the rollout has not completed", out["deployment_after_30s"] != "ready",
          out["deployment_after_30s"])
    known = {}
    out["released"] = roll(cl, part, "L", rng, tag, FULL - 1, known, rev=4, label="full-roll, after scale 14")
    return out


def cron_and_handler_case(cl, part, rng, tag):
    """A scheduled run and a handler run on a cluster with no free address, then with two."""
    out = {}
    deploy(cl, [app_spec(FULL, tag, 4)])
    kind, ps, ns = settle(cl, FULL)
    check(part, "L", "runs: 15 pods placed, no address free", kind == "placed", (kind, len(ps)))
    base = {m: n["containers"] for m, n in ns.items()}
    deploy(cl, [job_spec("e22cron", schedule="* * * * *"), job_spec("e22hook", on=["app.created"], schedule=None)])
    tick = dict(SPEC, id="tick", scale=0)
    deploy(cl, [{"kind": "app", "spec": tick}])

    def both():
        c, h = runs_of(cl, "e22cron"), runs_of(cl, "e22hook")
        return (c, h) if c and h else False
    got = R.wait_until("a cron run and a handler run", both, 90, 1, say)
    check(part, "L", "runs: the cron occurrence and the handler event each made a run", bool(got), "")
    if not got:
        return out
    seen = []
    t0 = time.time()
    while time.time() - t0 < 20:
        n = nets()
        seen.append((round(time.time() - t0, 1), [r["state"] for r in runs_of(cl, "e22cron")],
                     [r["state"] for r in runs_of(cl, "e22hook")], {m: v["containers"] for m, v in n.items()} == base))
        time.sleep(2)
    out["while_full"] = seen
    check(part, "L", "runs: for 20 s with no free address both runs stay pending and no container is added",
          all(set(s[1]) == {"pending"} and set(s[2]) == {"pending"} and s[3] for s in seen), seen)
    deploy(cl, [app_spec(FULL - 2, tag, 4)])

    def running():
        c, h = runs_of(cl, "e22cron"), runs_of(cl, "e22hook")
        n = nets()
        total = sum(len(v["containers"]) for v in n.values())
        return (c, h, n) if "running" in [r["state"] for r in c] and "running" in [r["state"] for r in h] and total == FULL else False
    got = R.wait_until("both runs running", running, 120, 2, say)
    check(part, "L", "runs: with two addresses free both runs start", bool(got),
          got and ([r["state"] for r in got[0]], [r["state"] for r in got[1]]))
    if got:
        ps = pods(cl)
        app_addr = {p["addr"] for p in placed(ps)}
        everything = [(m, name, a) for m, v in got[2].items() for name, a in v["containers"]]
        others = [(m, name, a) for m, name, a in everything if a not in app_addr]
        addrs = [a for _, _, a in everything]
        out["after"] = {"app_pods": len(placed(ps)), "run_containers": others, "addresses": sorted(addrs)}
        check(part, "L", "runs: each run holds its own address of a block, none shared with an app pod",
              len(app_addr) == FULL - 2 and len(others) == 2 and len(addrs) == len(set(addrs))
              and all(a in pod_hosts(got[2][m]["subnet"]) for m, _, a in everything), out["after"])
    st, body = cl.api().call("POST", "/v3/jobs/e22cron:pause", body={})
    out["pause_status"] = st
    for job in ("e22cron", "e22hook"):
        for r in runs_of(cl, job):
            if r["state"] in ("pending", "running"):
                cl.api().call("POST", f"/v3/runs/{r['id']}:cancel", body={})
        R.wait_until(f"runs of {job} finished", lambda j=job: all(r["state"] not in ("pending", "running") for r in runs_of(cl, j)),
                     120, 2, say)
        delete(cl, f"/v3/jobs/{job}")
    return out


# ---- the cluster ------------------------------------------------------------------------------------------------

def bring_up():
    if REUSE:
        return Cluster(R.read_key("src"))
    key = R.init_cluster("m1", "e22", "src", extra=["--machine-prefix", "29"])
    for m in ("m2", "m3"):
        rc, body, sec = R.join(m, "m1", role="controller")
        check("setup", None, f"{m} joins as controller", rc == 0, (rc, round(sec, 1)))
    cl = Cluster(key)
    check("setup", None, "three active machines, each a voting controller",
          R.wait_until("3 voters", lambda: sorted(m["raft_role"] for m in cl.api().items("/v3/machines")
                       if m["state"] == "active") == ["follower", "follower", "leader"], 180, 2, say), "")
    return cl


def sdk_specs(cl_key):
    """The wire form of the declarations, as the SDK writes them."""
    code = ("a = App('e22', image='" + IMG + "', port=None, scale=1, reserved_cpu=0.001, max_cpu=0.01, "
            "reserved_memory='16Mi', stop_timeout='5s', command=['sh', '-c', \"trap 'exit 0' TERM; sleep 3600 & wait\"])\n"
            "j = Job('j', image='" + IMG + "', reserved_cpu=0.001, max_cpu=0.01, reserved_memory='16Mi', stop_timeout='5s')\n"
            "print(json.dumps([a.to_dict(), j.to_dict()]))")
    rc, out, err = R.sdk(R.ip("m1"), cl_key, code)
    if rc:
        raise RuntimeError(f"sdk: {err[-400:]}")
    return json.loads(out.strip().splitlines()[-1])


def main():
    global SPEC, JOB_BASE
    say(f"start: seeds {SEEDS[0]}..{SEEDS[-1]}, live {LIVE}, reuse {REUSE}; {uptime()}")
    cl = bring_up()
    SPEC, job = sdk_specs(R.read_key("src"))
    JOB_BASE = {k: v for k, v in job.items() if k in ("infrastructure", "timeout")}
    say(f"app spec: {json.dumps(SPEC)}")
    leader = [m["id"] for m in cl.api().items("/v3/machines") if m.get("raft_role") == "leader"]
    say(f"leader {leader}; machines {[(m['id'], m.get('raft_role')) for m in cl.api().items('/v3/machines')]}")
    if LIVE:
        rng = random.Random(0)
        say(f"=== part L: 3 machines at /29; {uptime()}")
        try:
            obs, known, subnets = one_seed(cl, "L", "L", rng, "live")
            pend_ok = obs["fill"].get("scale") == FULL + 1
            if pend_ok:
                t0 = time.time()
                obs["full_rolling"] = full_rolling_case(cl, "L", rng, "live")
                obs["cron_and_handler"] = cron_and_handler_case(cl, "L", rng, "live")
                obs["cases_s"] = round(time.time() - t0, 1)
            obs["no_max_cpu"] = no_max_cpu_case(cl)
        except Exception as e:  # noqa: BLE001
            import traceback
            check("L", "L", "EXCEPTION", False, traceback.format_exc()[-800:])
            obs = {"exception": repr(e)}
        json.dump(obs, open(os.path.join(OUT, "live.json"), "w"), indent=1, default=str)
        say(f"=== part L done: {sum(1 for r in RESULTS if r['part'] == 'L' and not r['ok'])} failing checks, {obs.get('s')} s; {uptime()}")
    for seed in SEEDS:
        rng = random.Random(seed)
        say(f"=== seed {seed}; {uptime()}")
        try:
            obs, _, _ = one_seed(cl, "S", seed, rng, f"s{seed}")
        except Exception as e:  # noqa: BLE001
            import traceback
            check("S", seed, "EXCEPTION", False, traceback.format_exc()[-800:])
            obs = {"seed": seed, "exception": repr(e)}
        json.dump(obs, open(os.path.join(OUT, "seeds", f"{seed}.json"), "w"), default=str)
        ev = obs.get("events", {})
        say(f"=== seed {seed} done: {sum(1 for r in RESULTS if r['seed'] == seed and not r['ok'])} failing checks, "
            f"pending at scale {obs.get('fill', {}).get('scale')}, surges {len(ev.get('surges', []))}, "
            f"with one free address {ev.get('surges_with_one_free_address')}, roll {obs.get('roll', {}).get('s')} s, "
            f"seed {obs.get('s')} s; {uptime()}")
    for m in MACHINES:
        rc, out, err = R.mx(m, "sh", "-c", "journalctl -u nca --no-pager | grep -c -i 'address already in use' ; true")
        check("end", None, f"the daemon log of {m} has no 'address already in use' line", out.decode().strip() == "0", out.decode().strip())
    name = f"results-{SEEDS[0]}-{SEEDS[-1]}.json"
    json.dump(RESULTS, open(os.path.join(OUT, name), "w"), indent=0, default=str)
    names = {}
    for r in RESULTS:
        n = names.setdefault((r["part"], r["name"]), [0, 0])
        n[0 if r["ok"] else 1] += 1
    say("SUMMARY by check name (pass, fail):")
    for (part, cname), (ok, bad) in names.items():
        say(f"  {part} {cname}: {ok} pass, {bad} fail")
    fails = [r for r in RESULTS if not r["ok"]]
    say(f"TOTAL {len(RESULTS)} checks, {len(fails)} fail; {uptime()}")
    return 1 if fails else 0


SPEC, JOB_BASE = {}, {}

if __name__ == "__main__":
    sys.exit(main())
