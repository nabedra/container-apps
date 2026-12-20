#!/usr/bin/env python3
"""REC-015: a reboot starts stateless instances from the cached view. Run on the WSL host after up.sh and setup.py.

    python3 run.py OUTDIR --calibrate                       # two undisturbed starts, writes OUTDIR/bounds.json
    python3 run.py OUTDIR --bounds BOUNDS --seeds 1-50 --budget-min 45 --min-rounds 20
    python3 run.py OUTDIR --bounds BOUNDS --seeds 2,4,6     # the negative control: only the rounds of kind (b)

EXPECTATIONS (written before the first run; none changes after a failure)

A round is one seed. The seed (random.Random(15000 + seed)) chooses: the member M (m4 or m5; a member, not a voter), two
apps of kinds H (port 8080 and a health check), P (port, no health check) or N (no port), their scales (3 to 7 pods in
all, at least 3), what is released while M is down (nothing, one app scaled down by one, or one app removed), what is
added while M is down (nothing, one app scaled up, or a new app of 1 or 2 pods), and the kind of the round: odd seeds
(a), voters reachable; even seeds (b), M cut off from every voter. Every pod is pinned to M with `requires`.

The reboot is `docker restart -t 120` of M's machine container (systemd as init, its inner Docker too). A seed that
releases or adds something while M is down uses `docker stop -t 120`, the change through m1's API, `docker start` of the
same container (the same operations, split, so that M is down while the change is made). In (b) the flag of the cut is set
before the reboot and the unit `rec015-cut` drops, in M's own network namespace, every packet from and to the three
voters before network-pre, docker.service and nca.service start; it is lifted at HOLD seconds after the daemon's start.

Definitions. Daemon start: the epoch of the first journal line of nca.service in the boot (`journalctl -o short-unix`).
Ready (seen from M): the container of the instance is `running` and, for an app of kind H, an HTTP GET of its health path
from M to its address answers 2xx or 3xx (the sampler's PB lines), in the sample; the time is that sample's time.
The cached view: the row of `view` in M's `local.db` (and its `view_endpoint` rows) read right before the reboot. Its
instances: the allocations in state `active`. The instance of a container: its name nca-<app>-main-<slot>-g<generation>.
BOUND_CACHE = machine_reconcile_interval (5 s, `lib.rs:471`, read back from /etc/nca/config.json) + 30 s + S, S = the
largest time from the daemon's start to Ready of any instance in the calibration start C1 (7 pods, voters reachable,
nothing changed). BOUND_FOLLOW = 5 s + 30 s + S2, S2 = the largest time, in the calibration start C2 (voters reachable, one
app removed and one with 2 pods added while M is down), from the daemon's start to the Ready of an added instance and to
the removal of the last container of a released one. HOLD = BOUND_CACHE + 10 s.

Per round (CHECK lines; a round passes when all of its checks are true):
  PRE      right before the reboot docker ps on M lists at least 3 containers of the round running, one per instance of the
           plan, the API lists all of its pods ready on M, and the Active allocations of the stored view are exactly those
           instances (the stored view is the voter's view of M: it lists what the API lists).
  STOPPED  after the reboot, in the first sample of docker ps -a taken before the daemon started, every container of PRE is
           `exited` and none is running, and in every sample between the stop and the daemon's start none is running.
  CUT (b)  from M at daemon start + 20 s and before the lift: a GET to each of the three voters times out (curl exit 28);
           the DROP rules counted packets; the unit's systemd stamp is before nca's; `nca status` of M shows view_cursor
           fixed at the stored cursor and view_age_ms growing.
  CACHE (b) every instance of the cached view is Ready within BOUND_CACHE of the daemon's start and before the lift, one
           container each (never two containers of one slot in any sample); no instance that was added meanwhile has a
           container before the lift; every instance released meanwhile is still running at the lift.
  CACHE (a) every instance that is in both the cached view and the current view, and every added one, is Ready within
           BOUND_CACHE (BOUND_FOLLOW for an added one) of the daemon's start, one container each.
  VIEW (b) every sample of the stored view (cursor, confirmed_at, sha256 of body and of endpoint rows) from the daemon's
           start to the lift equals the one read before the reboot; M's own read right before the lift is byte-identical.
  FOLLOW   after the lift (b) or from the daemon's start (a): the containers of released instances are all gone (stopped and
           removed) and the added instances are Ready within BOUND_FOLLOW; the end state is one running container per
           instance of the plan after the changes, none else, the API lists those pods ready on M and the stored view's
           Active allocations are those instances (its cursor is higher than before when something changed).
The record's own sentences are judged over all rounds: every (a) round and every (b) round true. The negative control runs
the same CACHE (b) check on a daemon built without the cached view at start.
"""
import argparse
import gzip
import json
import os
import random
import re
import subprocess
import sys
import time

import common
from common import live, lib, MEMBERS, VOTERS, mid, run, nca, sdk, LOGDIR
from nabedra_container_apps import App

OUT = None
LOGF = None
RESULTS = []
CUR = {"seed": None}

KIND_NAMES = {"H": "port 8080 and health check /hostname", "P": "port 8080, no health check", "N": "no port, no health check"}
HOSTNAME_PATH = "/hostname"


def say(tag, data=None):
    line = lib.log(tag, data)
    LOGF.write(line + "\n")
    LOGF.flush()


def check(name, ok, **detail):
    d = {"seed": CUR["seed"], "check": name, "ok": bool(ok)}
    d.update(detail)
    RESULTS.append(d)
    say("CHECK", d)
    return bool(ok)


def savegz(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path, "wt") as f:
        f.write(text)


def savejson(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=str)


def load():
    with open("/proc/loadavg") as f:
        return f.read().split()[:3]


# ------------------------------------------------------------------------------------------------ plans

def make_app(spec, member, c_img):
    kind = spec["kind"]
    cmd = ["sleep", "100000"] if kind == "N" else ["httpd", "-f", "-p", "8080", "-h", "/etc"]
    kw = dict(image=c_img, port=None if kind == "N" else 8080, scale=spec["scale"], reserved_cpu=0.05, reserved_memory="32Mi",
              stop_timeout="1s", command=cmd, requires={"rec015": member})
    if kind == "H":
        kw["health"] = HOSTNAME_PATH
    return App(spec["id"], **kw)


def make_plan(seed):
    r = random.Random(15000 + seed)
    member = r.choice(MEMBERS)
    kinds = [r.choice("HPN"), r.choice("HPN")]
    s1, s2 = r.randint(1, 4), r.randint(1, 3)
    if s1 + s2 < 3:
        s1 += 3 - (s1 + s2)
    apps = [{"id": f"r{seed:02d}a", "kind": kinds[0], "scale": s1}, {"id": f"r{seed:02d}b", "kind": kinds[1], "scale": s2}]
    ops = []
    release = r.choice([None, "scale_down", "remove_app"])
    add = r.choice([None, "scale_up", "new_app"])
    target = r.choice(apps)
    if release == "scale_down" and target["scale"] < 2:
        release = "remove_app"
    if release == "scale_down":
        ops.append({"op": "scale", "app": target["id"], "scale": target["scale"] - 1})
    elif release == "remove_app":
        ops.append({"op": "remove", "app": target["id"]})
    others = [a for a in apps if a is not target] if release else apps
    if add == "scale_up":
        t2 = r.choice(others)
        ops.append({"op": "scale", "app": t2["id"], "scale": t2["scale"] + r.randint(1, 2)})
    elif add == "new_app":
        ops.append({"op": "new", "app": f"r{seed:02d}c", "kind": r.choice("HPN"), "scale": r.randint(1, 2)})
    return {"seed": seed, "member": member, "mode": "a" if seed % 2 else "b", "apps": apps, "ops": ops,
            "release": release, "add": add}


def calibration_plans():
    c1 = {"seed": 901, "member": "m4", "mode": "a", "apps": [{"id": "r90a", "kind": "H", "scale": 4}, {"id": "r90b", "kind": "H", "scale": 3}],
          "ops": [], "release": None, "add": None}
    c2 = {"seed": 902, "member": "m4", "mode": "a", "apps": [{"id": "r91a", "kind": "H", "scale": 2}, {"id": "r91b", "kind": "P", "scale": 2}],
          "ops": [{"op": "remove", "app": "r91b"}, {"op": "new", "app": "r91c", "kind": "H", "scale": 2}], "release": "remove_app", "add": "new_app"}
    return [c1, c2]


def plan_state(plan):
    """{app: (kind, scale)} before the reboot, after the changes, and the set of released and added (app, slot)."""
    before = {a["id"]: (a["kind"], a["scale"]) for a in plan["apps"]}
    after = dict(before)
    for o in plan["ops"]:
        if o["op"] == "remove":
            after.pop(o["app"])
        elif o["op"] == "scale":
            after[o["app"]] = (after[o["app"]][0], o["scale"])
        elif o["op"] == "new":
            after[o["app"]] = (o["kind"], o["scale"])
    slots = lambda st: {(a, i) for a, (k, n) in st.items() for i in range(n)}  # noqa: E731
    sb, sa = slots(before), slots(after)
    return before, after, sb, sa, sb - sa, sa - sb


NAME_RE = re.compile(r"nca-(r\d\d[abc])-main-(\d+)-g(\d+)$")


def key_of(name):
    m = NAME_RE.match(name)
    return (m.group(1), int(m.group(2)), int(m.group(3))) if m else None


# ------------------------------------------------------------------------------------------------ cluster state

def pods_of(c, app):
    try:
        return [lib.pod_row(p) for p in c.apps.pods(app)]
    except Exception:  # noqa: BLE001
        return []


def teardown(c, member):
    try:
        for a in c.apps.list():
            c.apps.remove(a.id)
    except Exception as e:  # noqa: BLE001
        say("TEARDOWN_ERR", str(e)[:200])
    t0 = time.time()
    while time.time() - t0 < 120:
        try:
            if not common.workload(common.docker_ps(member)["lines"]) and not list(c.apps.list()):
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.5)
    return False


def settle_and_snapshot(c, member, state_before, timeout=150):
    """Wait until all pods of the plan run and are ready on M, M's view cursor is quiet for 6 s and its stored view lists them."""
    t0 = time.time()
    want = {(a, i) for a, (k, n) in state_before.items() for i in range(n)}
    quiet = 0
    last = None
    while time.time() - t0 < timeout:
        try:
            ps = common.workload(common.docker_ps(member)["lines"])
            running = {key_of(n)[:2] for _, st, n in ps if st == "running" and key_of(n)}
            api_ok = all(len(rows) == n and all(p["ready"] and p["machine_id"] == mid(member) for p in rows)
                         for a, (k, n) in state_before.items() for rows in [pods_of(c, a)])
            st = nca(member, "status")["json"] or {}
            cur = (st.get("local") or {}).get("view_cursor")
            if running == want and len(ps) == len(want) and api_ok and cur == last and cur is not None:
                quiet += 1
            else:
                quiet = 0
            last = cur
            if quiet >= 3:
                snap = common.view_snapshot(member)
                act = {key_of(n)[:2] for n, *_ in common.active_allocations(snap["body"])}
                if act == want and snap["cursor"] == cur:
                    return snap, ps
                quiet = 0
        except Exception as e:  # noqa: BLE001
            say("SETTLE_ERR", str(e)[:200])
            quiet = 0
        time.sleep(2)
    return None, None


def apply_ops(c, plan, img, member):
    done = []
    kinds = {a["id"]: a["kind"] for a in plan["apps"]}
    scales = {a["id"]: a["scale"] for a in plan["apps"]}
    for o in plan["ops"]:
        t = time.time()
        try:
            if o["op"] == "remove":
                c.apps.remove(o["app"])
            elif o["op"] == "scale":
                c.deploy(make_app({"id": o["app"], "kind": kinds[o["app"]], "scale": o["scale"]}, member, img))
            elif o["op"] == "new":
                c.deploy(make_app({"id": o["app"], "kind": o["kind"], "scale": o["scale"]}, member, img))
            done.append({"op": o, "ok": True, "seconds": round(time.time() - t, 2)})
        except Exception as e:  # noqa: BLE001
            done.append({"op": o, "ok": False, "error": f"{type(e).__name__}: {e}"[:300]})
    return done


def lift(member):
    t0 = time.time()
    r = run(member, "/usr/local/bin/rec015-cut.sh", "lift")
    t1 = time.time()
    b = e = None
    for line in r["out"].splitlines():
        if line.startswith("LIFT_BEGIN"):
            b = float(line.split()[1])
        if line.startswith("LIFT_END"):
            e = float(line.split()[1])
    return {"rc": r["rc"], "host_before": t0, "host_after": t1, "begin": b, "end": e, "left_rules": run(member, "iptables", "-S")["out"]}


def end_state(c, member, after):
    """(ok, detail): one running container per instance of `after`, none else (any state); the API lists them ready on M."""
    ps = common.workload(common.docker_ps(member)["lines"])
    want = {(a, i) for a, (k, n) in after.items() for i in range(n)}
    by_slot = {}
    for _, st, n in ps:
        k = key_of(n)
        if k:
            by_slot.setdefault(k[:2], []).append(st)
    ok = set(by_slot) == want and all(v == ["running"] for v in by_slot.values())
    api = {}
    for a, (k, n) in after.items():
        rows = pods_of(c, a)
        api[a] = [(p["slot"], p["ready"], p["machine_id"]) for p in rows]
        ok = ok and len(rows) == n and all(p["ready"] and p["machine_id"] == mid(member) for p in rows)
    return ok, {"slots": {f"{a}/{i}": v for (a, i), v in sorted(by_slot.items())}, "api": api}


# ------------------------------------------------------------------------------------------------ one round

def clear_logs(m):
    run(m, "sh", "-c", f": > {LOGDIR}/samples.txt; : > {LOGDIR}/events.jsonl; : > {LOGDIR}/cut.log; : > {LOGDIR}/nca.log")


def pull_logs(m, rdir):
    s = common.pull(m, f"{LOGDIR}/samples.txt")
    e = common.pull(m, f"{LOGDIR}/events.jsonl")
    n = common.pull(m, f"{LOGDIR}/nca.log")
    cl = common.pull(m, f"{LOGDIR}/cut.log")
    savegz(os.path.join(rdir, "samples.txt.gz"), s)
    savegz(os.path.join(rdir, "events.jsonl.gz"), e)
    savegz(os.path.join(rdir, "nca-journal.txt.gz"), n)
    savejson(os.path.join(rdir, "cut.log.json"), cl.splitlines())
    return common.parse_samples(s), common.parse_events(e)


def sample_rows(samples, t0, t1):
    return [s for s in samples if t0 <= s["t"] < t1]


def containers_in(s):
    """[(key, name, state)] of the containers of the round in a sample."""
    out = []
    for i, v in s["ps"].items():
        k = key_of(v["name"])
        if k:
            out.append((k, v["name"], v["state"]))
    return out


def ready_in(s, name, probed_apps):
    k = key_of(name)
    st = next((v["state"] for v in s["ps"].values() if v["name"] == name), None)
    if st != "running":
        return False
    if k[0] in probed_apps:
        code = s["pb"].get(name)
        return bool(code) and code[0] in "23"
    return True


def first_ready_offsets(samples, names_or_slots, t_from, t_to, probed_apps, by="slot"):
    """{slot: first sample time (>= t_from, < t_to) at which a container of that slot is Ready}."""
    first = {}
    for s in sample_rows(samples, t_from, t_to):
        for k, name, st in containers_in(s):
            if by == "slot" and k[:2] in names_or_slots and k[:2] not in first and ready_in(s, name, probed_apps):
                first[k[:2]] = s["t"]
    return first


def gone_time(samples, slots, t_from, t_to):
    """First sample time at which none of the slots has a container (any state), or None."""
    for s in sample_rows(samples, t_from, t_to):
        if not any(k[:2] in slots for k, _, _ in containers_in(s)):
            return s["t"]
    return None


def run_round(plan, c, img, bounds, calibrate=False):
    seed = plan["seed"]
    CUR["seed"] = seed
    M = plan["member"]
    mode = plan["mode"]
    rdir = os.path.join(OUT, "rounds", f"seed{seed:03d}")
    before, after, sb, sa, released, added = plan_state(plan)
    probed = {a for a, (k, n) in {**before, **after}.items() if k == "H"}
    say("ROUND", {"seed": seed, "mode": mode, "member": M, "apps": plan["apps"], "ops": plan["ops"], "release": plan["release"], "add": plan["add"],
                  "pods_before": len(sb), "pods_after": len(sa), "load": load()})
    res = {"plan": plan, "load_start": load(), "t_start": time.time()}
    if not teardown(c, M):
        check("round setup: the machine has no container of an earlier round", False)
        return res
    common.set_probes(M, [(a, 8080, HOSTNAME_PATH) for a in sorted(probed)])
    common.run(M, "/usr/local/bin/rec015-cut.sh", "lift")
    # deploy and settle
    t = time.time()
    c.deploy(*[make_app(a, M, img) for a in plan["apps"]]).wait_ready(timeout="300s")
    res["deploy_s"] = round(time.time() - t, 1)
    snap, ps_pre = settle_and_snapshot(c, M, before)
    if snap is None:
        check("PRE: all pods of the round run and are ready on M, the stored view lists exactly them", False)
        return res
    api_pre = {a: [(p["slot"], p["ready"], p["machine_id"]) for p in pods_of(c, a)] for a in before}
    pre_names = sorted(n for _, _, n in ps_pre)
    check("PRE: docker ps on M lists the round's containers running (at least 3, one per instance), the API lists every pod ready on M, the stored view's Active allocations are exactly those instances",
          len(pre_names) >= 3 and len(pre_names) == len(sb), n_running=len(pre_names), docker_ps=[f"{st} {n}" for _, st, n in ps_pre],
          api=api_pre, view_cursor=snap["cursor"], view_body_sha=snap["body_sha"], view_endpoints_sha=snap["endpoints_sha"])
    savegz(os.path.join(rdir, "view-pre.json.gz"), json.dumps({"cursor": snap["cursor"], "confirmed_at": snap["confirmed_at"], "body": snap["body"], "endpoints": snap["endpoints"]}))
    cache_alloc = common.active_allocations(snap["body"])
    cache_slots = {key_of(n)[:2] for n, *_ in cache_alloc}
    res["cache_instances"] = [n for n, *_ in cache_alloc]
    clear_logs(M)
    if mode == "b":
        run(M, "/usr/local/bin/rec015-cut.sh", "arm")
    # the reboot
    split = bool(plan["ops"])
    res["split"] = split
    t_cmd = time.time()
    say("REBOOT", {"how": "stop, change, start" if split else "docker restart", "load": load()})
    ops_done = []
    if split:
        subprocess.run(["docker", "stop", "-t", "120", live.container(M)], check=True, capture_output=True)
        t_stopped = time.time()
        ops_done = apply_ops(c, plan, img, M)
        t_ops = time.time()
        subprocess.run(["docker", "start", live.container(M)], check=True, capture_output=True)
        t_boot = time.time()
    else:
        subprocess.run(["docker", "restart", "-t", "120", live.container(M)], check=True, capture_output=True)
        t_boot = time.time()
        t_stopped = t_ops = None
    res.update({"t_cmd": t_cmd, "t_stopped": t_stopped, "t_boot_cmd_returned": t_boot, "ops": ops_done})
    t_alive = None
    for _ in range(600):
        try:
            if common.alive(M):
                t_alive = time.time()
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    if t_alive is None:
        check("the machine came back (docker and the daemon active)", False)
        return res
    dstart, jtext = common.daemon_start_epoch(M)
    res.update({"t_alive": t_alive, "daemon_start": dstart})
    if dstart is None:
        check("the daemon's start is read from the journal", False, journal=jtext[:300])
        return res
    say("BOOT", {"daemon_start": dstart, "s_from_boot_cmd_returned": round(dstart - t_boot, 2), "ops": ops_done, "load": load()})
    B = bounds["cache"]
    BF = bounds["follow"]
    hold = B + 10
    probes = {}
    lf = None
    if mode == "b":
        cl = run(M, "cat", f"{LOGDIR}/cut.log")["out"].splitlines()
        t_applied = float(cl[-1].split()[0]) if cl and "applied by boot" in cl[-1] else None
        res["cut_applied_at"] = t_applied

        def proof(tag):
            st = (nca(M, "status")["json"] or {}).get("local", {})
            return {"tag": tag, "at": time.time(), "curl_rc": common.curl_voters(M), "drop": common.drop_counters(M),
                    "view_cursor": st.get("view_cursor"), "view_age_ms": st.get("view_age_ms"), "stamps": common.systemd_stamps(M), "load": load()}
        while time.time() < dstart + 20:
            time.sleep(0.25)
        probes["p20"] = proof("p20")
        while time.time() < dstart + hold - 18:
            time.sleep(0.25)
        probes["pend"] = proof("pend")
        vsnap = common.view_snapshot(M)
        while time.time() < dstart + hold:
            time.sleep(0.25)
        lf = lift(M)
        say("LIFT", {k: lf[k] for k in ("rc", "begin", "end")})
        res["lift"] = lf
        res["probes"] = probes
        res["view_before_lift"] = {k: vsnap[k] for k in ("cursor", "confirmed_at", "body_sha", "endpoints_sha")}
        savegz(os.path.join(rdir, "view-before-lift.json.gz"), json.dumps({"cursor": vsnap["cursor"], "body": vsnap["body"], "endpoints": vsnap["endpoints"]}))
    # wait for the end state
    t_wait0 = time.time()
    deadline = (lf["begin"] if lf else dstart) + (BF if mode == "b" else max(B, BF)) + 25
    good = 0
    t_end = None
    detail = None
    while time.time() < deadline:
        try:
            ok, detail = end_state(c, M, after)
        except Exception as e:  # noqa: BLE001
            ok, detail = False, {"error": str(e)[:200]}
        good = good + 1 if ok else 0
        if good >= 2:
            t_end = time.time()
            break
        time.sleep(1.5)
    time.sleep(3)
    res["t_end_state"] = t_end
    res["end_detail"] = detail
    samples, events = pull_logs(M, rdir)
    post = common.view_snapshot(M)
    savegz(os.path.join(rdir, "view-post.json.gz"), json.dumps({"cursor": post["cursor"], "confirmed_at": post["confirmed_at"], "body": post["body"], "endpoints": post["endpoints"]}))
    res["view_post"] = {k: post[k] for k in ("cursor", "confirmed_at", "body_sha", "endpoints_sha")}
    judge(plan, c, res, samples, events, snap, cache_alloc, cache_slots, released, added, before, after, probed, bounds, post, lf, dstart, t_boot, t_cmd, t_stopped, ps_pre)
    res["load_end"] = load()
    res["t_end"] = time.time()
    savejson(os.path.join(rdir, "round.json"), res)
    return res


def judge(plan, c, res, samples, events, snap, cache_alloc, cache_slots, released, added, before, after, probed, bounds, post, lf, dstart, t_boot, t_cmd, t_stopped, ps_pre):
    M = plan["member"]
    mode = plan["mode"]
    B, BF = bounds["cache"], bounds["follow"]
    t_end_obs = (lf["begin"] if lf else dstart) + 200
    # STOPPED: the containers of PRE stopped by the reboot
    pre_ids = {i for i, _, _ in ps_pre}
    boot_win = [s for s in samples if t_boot <= s["t"] < dstart]
    first = next((s for s in samples if s["t"] >= t_boot), None)
    first_states = None
    finished_in_window = None
    if first:
        first_states = sorted((v["name"], v["state"]) for v in first["ps"].values() if key_of(v["name"]))
        win_lo, win_hi = t_cmd - 2, (t_boot + 2)
        finished_in_window = [bool(win_lo <= i["finished"] <= win_hi) for i in first["in"].values() if key_of(i["name"])]
    running_before_daemon = sum(1 for s in boot_win for _, _, st in containers_in(s) if st == "running")
    ok = bool(first) and first["t"] < dstart and first_states and len(first_states) == len(pre_ids) and all(st == "exited" for _, st in first_states) \
        and running_before_daemon == 0 and finished_in_window and all(finished_in_window)
    check("STOPPED: after the reboot every container of PRE is exited in the first sample before the daemon started (FinishedAt inside the reboot), none running in any sample before the daemon's start",
          ok, first_sample_at=first and round(first["t"] - dstart, 2), first_sample_states=first_states, samples_before_daemon=len(boot_win),
          running_samples_before_daemon=running_before_daemon, finished_inside_reboot=finished_in_window)
    # the cut, in force before the daemon
    if mode == "b":
        pr = res.get("probes", {})
        ok_cut = all(rc == 28 for p in pr.values() for rc in p["curl_rc"].values()) and len(pr) == 2
        drop_ok = all(v > 0 for v in pr["pend"]["drop"].values()) if pr.get("pend") else False
        st = pr.get("pend", {}).get("stamps", {})
        order = bool(st) and 0 < st["rec015-cut"]["ActiveEnterTimestampMonotonic"] <= st["nca"]["InactiveExitTimestampMonotonic"]
        order2 = res.get("cut_applied_at") is not None and res["cut_applied_at"] < dstart
        cur_fixed = pr["p20"]["view_cursor"] == pr["pend"]["view_cursor"] == snap["cursor"]
        age_grows = (pr["pend"]["view_age_ms"] or 0) > (pr["p20"]["view_age_ms"] or 0) + 20000
        check("CUT: from M each of the 3 voters times out (curl 28) at +20 s and before the lift, DROP rules count packets, the cut was applied before the daemon started, view_cursor fixed at the stored one and view_age_ms growing",
              ok_cut and drop_ok and order and order2 and cur_fixed and age_grows, curl={k: v["curl_rc"] for k, v in pr.items()},
              drop_end=pr["pend"]["drop"], stamps_order=order, cut_applied_before_daemon_s=res.get("cut_applied_at") and round(dstart - res["cut_applied_at"], 2),
              view_cursor={k: v["view_cursor"] for k, v in pr.items()}, stored_cursor=snap["cursor"],
              view_age_ms={k: v["view_age_ms"] for k, v in pr.items()}, held_s=round(lf["begin"] - dstart, 1), hold_planned_s=B + 10)
    # CACHE
    t_hi = lf["begin"] if lf else dstart + B + 30
    if mode == "b":
        want = cache_slots
        offs = first_ready_offsets(samples, want, dstart, t_hi, probed)
        late = {f"{a}/{i}": round(offs[(a, i)] - dstart, 2) for (a, i) in sorted(offs)}
        missing = sorted(f"{a}/{i}" for (a, i) in want if (a, i) not in offs)
        worst = max([o - dstart for o in offs.values()] or [0])
        # one container each: never two containers of one slot in any sample of the window
        dup = 0
        for s in sample_rows(samples, dstart, t_hi):
            cnt = {}
            for k, _, _ in containers_in(s):
                cnt[k[:2]] = cnt.get(k[:2], 0) + 1
            dup = max(dup, max(cnt.values() or [0]))
        added_started = sorted({f"{a}/{i}" for s in sample_rows(samples, dstart, t_hi) for k, _, st in containers_in(s) for a, i in [k[:2]] if (a, i) in added})
        rel_still = []
        if released:
            last = next((s for s in reversed(sample_rows(samples, dstart, t_hi))), None)
            rel_still = sorted(f"{a}/{i}" for (a, i) in released if last and any(k[:2] == (a, i) and st == "running" for k, _, st in containers_in(last)))
        pr_ready = {}
        for s in sample_rows(samples, dstart, t_hi):
            for kk, body in s["pr"].items():
                if '"ready"' in body.lower() or "ready" in body.lower().split('"status"')[-1][:12]:
                    pr_ready.setdefault(kk, round(s["t"] - dstart, 2))
        check(f"CACHE (b): every instance of the cached view is Ready within BOUND_CACHE ({B:.1f} s) of the daemon's start and before the lift, one container each; none added meanwhile started; released ones still running at the lift",
              not missing and worst <= B and dup <= 1 and not added_started and len(rel_still) == len(released),
              instances=len(want), ready_offsets_s=late, missing=missing, worst_s=round(worst, 2), bound_s=round(B, 1), max_containers_per_slot=dup,
              added_started_before_lift=added_started, released_running_at_lift=rel_still, released=sorted(f"{a}/{i}" for a, i in released),
              daemon_pending_reports_ready_s=pr_ready)
        # VIEW (b)
        vs = [s["vw"] for s in sample_rows(samples, dstart, t_hi) if s["vw"]]
        same = bool(vs) and all(v["cursor"] == str(snap["cursor"]) and v["body"] == snap["body_sha"] and v["endpoints"] == snap["endpoints_sha"] for v in vs)
        bl = res["view_before_lift"]
        ident = bl["body_sha"] == snap["body_sha"] and bl["endpoints_sha"] == snap["endpoints_sha"] and bl["cursor"] == snap["cursor"] and bl["confirmed_at"] == snap["confirmed_at"]
        check("VIEW (b): the stored view (cursor, confirmed_at, body, endpoint rows) read before the reboot, in every sample from the daemon's start to the lift, and read right before the lift, is one and the same",
              same and ident, samples_in_window=len(vs), cursor=snap["cursor"], confirmed_at=snap["confirmed_at"], body_sha=snap["body_sha"],
              distinct=sorted({(v["cursor"], v["body"], v["endpoints"]) for v in vs}))
    else:
        keep = {k for k in cache_slots if k in {(a, i) for a, (kd, n) in after.items() for i in range(n)}}
        want_add = added
        offs = first_ready_offsets(samples, keep | want_add, dstart, dstart + B + 60, probed)
        late = {f"{a}/{i}": round(offs[(a, i)] - dstart, 2) for (a, i) in sorted(offs)}
        miss_keep = sorted(f"{a}/{i}" for (a, i) in keep if (a, i) not in offs)
        miss_add = sorted(f"{a}/{i}" for (a, i) in want_add if (a, i) not in offs)
        worst_keep = max([offs[k] - dstart for k in keep if k in offs] or [0])
        worst_add = max([offs[k] - dstart for k in want_add if k in offs] or [0])
        dup = 0
        for s in sample_rows(samples, dstart, res.get("t_end_state") or dstart + B + 60):
            cnt = {}
            for k, _, _ in containers_in(s):
                cnt[k[:2]] = cnt.get(k[:2], 0) + 1
            dup = max(dup, max(cnt.values() or [0]))
        rel_started = sorted({f"{a}/{i}" for e in events if e["action"] == "start" and dstart <= e["t"] for k in [key_of(e["name"])] if k for a, i in [k[:2]] if (a, i) in released})
        check(f"CACHE (a): every instance in both the cached and the current view is Ready within BOUND_CACHE ({B:.1f} s) of the daemon's start, every added one within BOUND_FOLLOW ({BF:.1f} s), one container each",
              not miss_keep and not miss_add and worst_keep <= B and worst_add <= BF and dup <= 1,
              kept=len(keep), added=len(want_add), ready_offsets_s=late, missing_kept=miss_keep, missing_added=miss_add, worst_kept_s=round(worst_keep, 2),
              worst_added_s=round(worst_add, 2), max_containers_per_slot=dup, released_started_from_cache_after_boot=rel_started)
    # FOLLOW
    t_from = lf["begin"] if lf else dstart
    t_follow_hi = t_from + BF + 25
    gone = gone_time(samples, released, t_from, t_follow_hi) if released else t_from
    gone_off = None if gone is None else round(max(gone - t_from, 0), 2)
    if mode == "b":
        offs2 = first_ready_offsets(samples, added, t_from, t_follow_hi, probed)
        add_off = {f"{a}/{i}": round(offs2[(a, i)] - t_from, 2) for (a, i) in sorted(offs2)}
        add_missing = sorted(f"{a}/{i}" for (a, i) in added if (a, i) not in offs2)
        add_worst = max([v - t_from for v in offs2.values()] or [0])
    else:
        add_off = {k: v for k, v in late.items() if tuple([k.rsplit('/', 1)[0], int(k.rsplit('/', 1)[1])]) in added}
        add_missing = miss_add
        add_worst = worst_add
    ok_end = res.get("t_end_state") is not None
    act_post = {key_of(n)[:2] for n, *_ in common.active_allocations(post["body"])}
    want_post = {(a, i) for a, (k, n) in after.items() for i in range(n)}
    view_ok = act_post == want_post and (post["cursor"] > snap["cursor"] if plan["ops"] else post["cursor"] >= snap["cursor"])
    check(f"FOLLOW: released instances' containers are all gone (stopped and removed), added ones Ready, within BOUND_FOLLOW ({BF:.1f} s) of {'the lift' if mode == 'b' else 'the daemon start'}; end state is one running container per instance of the plan, the API lists them ready on M, the stored view's Active allocations are those instances",
          ok_end and gone is not None and gone_off <= BF and not add_missing and add_worst <= BF and view_ok,
          released=sorted(f"{a}/{i}" for a, i in released), released_gone_after_s=gone_off, added=sorted(f"{a}/{i}" for a, i in added), added_ready_after_s=add_off,
          added_worst_s=round(add_worst, 2), end_state_reached_s=None if res.get("t_end_state") is None else round(res["t_end_state"] - t_from, 1), end=res.get("end_detail"),
          view_before=snap["cursor"], view_after=post["cursor"], view_after_active_equals_plan=act_post == want_post)
    # released instances: stopped and removed (docker events)
    if released:
        ev = {}
        for e in events:
            k = key_of(e["name"])
            if k and k[:2] in released and e["action"] in ("stop", "kill", "die", "destroy") and e["t"] >= dstart:
                ev.setdefault(f"{k[0]}/{k[1]}", {}).setdefault(e["action"], round(e["t"] - t_from, 2))
        check("FOLLOW: every released instance has a destroy event of its container after the daemon's start", all("destroy" in ev.get(f"{a}/{i}", {}) for a, i in released), events=ev)


# ------------------------------------------------------------------------------------------------ main

def parse_seeds(text):
    out = []
    for part in text.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        elif part:
            out.append(int(part))
    return out


def calibrate(c, img):
    plans = calibration_plans()
    res = []
    for p in plans:
        r = run_round(p, c, img, {"cache": 1000.0, "follow": 1000.0}, calibrate=True)
        res.append(r)
    # S from C1: largest time from the daemon's start to Ready of any instance; S2 from C2: added Ready and released gone
    out = {}
    cfg = json.loads(live.mx("m4", "cat", "/etc/nca/config.json"))
    interval = cfg["machine_reconcile_interval"]["secs"] + cfg["machine_reconcile_interval"]["nanos"] / 1e9
    for name, p, r in (("c1", plans[0], res[0]), ("c2", plans[1], res[1])):
        rdir = os.path.join(OUT, "rounds", f"seed{p['seed']:03d}")
        with gzip.open(os.path.join(rdir, "samples.txt.gz"), "rt") as f:
            samples = common.parse_samples(f.read())
        before, after, sb, sa, released, added = plan_state(p)
        probed = {a for a, (k, n) in {**before, **after}.items() if k == "H"}
        d = res[0 if name == "c1" else 1].get("daemon_start")
        if d is None:
            continue
        keep = sa if name == "c1" else added
        offs = first_ready_offsets(samples, keep, d, d + 300, probed)
        worst = max([v - d for v in offs.values()] or [0])
        out[name] = {"ready_offsets_s": {f"{a}/{i}": round(v - d, 2) for (a, i), v in sorted(offs.items())}, "worst_ready_s": round(worst, 2), "instances": len(keep), "found": len(offs)}
        if name == "c2":
            g = gone_time(samples, released, d, d + 300)
            out[name]["released_gone_s"] = None if g is None else round(g - d, 2)
            out[name]["worst_s"] = round(max(worst, (g - d) if g else 0), 2)
    s1 = out["c1"]["worst_ready_s"]
    s2 = out["c2"].get("worst_s", out["c2"]["worst_ready_s"])
    bounds = {"machine_reconcile_interval_s": interval, "thirty_s": 30.0, "S_c1_s": s1, "S_c2_s": s2, "cache": interval + 30 + s1, "follow": interval + 30 + s2,
              "detail": out, "load": load()}
    savejson(os.path.join(OUT, "bounds.json"), bounds)
    say("BOUNDS", bounds)
    return bounds


def main():
    global OUT, LOGF
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--calibrate", action="store_true")
    ap.add_argument("--bounds")
    ap.add_argument("--seeds", default="")
    ap.add_argument("--budget-min", type=float, default=45)
    ap.add_argument("--min-rounds", type=int, default=20)
    args = ap.parse_args()
    OUT = os.path.abspath(args.out)
    os.makedirs(OUT, exist_ok=True)
    LOGF = open(os.path.join(OUT, "run.log"), "a")
    c = sdk()
    img = f"{live.SUBNET}.29:5000/live/busybox:stable"
    say("START", {"uptime": load(), "args": vars(args)})
    if args.calibrate:
        calibrate(c, img)
    else:
        with open(args.bounds) as f:
            bounds = json.load(f)
        seeds = parse_seeds(args.seeds)
        t0 = time.time()
        done = 0
        for s in seeds:
            if done >= args.min_rounds and done % 2 == 0 and (time.time() - t0) / 60 >= args.budget_min:
                say("BUDGET", {"stopped_before_seed": s, "rounds": done, "minutes": round((time.time() - t0) / 60, 1)})
                break
            try:
                run_round(make_plan(s), c, img, bounds)
            except Exception as e:  # noqa: BLE001
                check("round ran without a harness error", False, error=f"{type(e).__name__}: {e}"[:300])
            done += 1
            savejson(os.path.join(OUT, "results.json"), RESULTS)
        say("DONE", {"rounds": done, "minutes": round((time.time() - t0) / 60, 1), "load": load()})
    savejson(os.path.join(OUT, "results.json"), RESULTS)
    seeds_failed = sorted({r["seed"] for r in RESULTS if not r["ok"]})
    say("SUMMARY", {"checks": len(RESULTS), "false": sum(1 for r in RESULTS if not r["ok"]), "seeds_with_a_false_check": seeds_failed})
    return 0


if __name__ == "__main__":
    sys.exit(main())
