#!/usr/bin/env python3
"""COR-011: three enrolled controllers show three voters. One fresh cluster of three machines per seed.

    LIVE_PREFIX=nca-bl-cor011 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t3 NCA_BIN=<binary> \
        python3 run.py --seeds 1-50 --out DIR            the counted run
        python3 run.py --seeds 1 --third-role worker --out DIR     the control: the third machine joins as a worker

The base (network, registry, client) is made by ``fleet3.sh base``. For each seed this script makes three machine
containers (``fleet3.sh machines``, outside the timed part), then, with nothing else done to the cluster:

    nca init on machine A                                  (A, B, C: a permutation of m1, m2, m3 drawn from the seed)
    machines.invite(role="controller") through the endpoint of A, nca join on B       (SDK invite, CLI join)
    machines.invite(role=<third role>) through the endpoint of A or B (seed), nca join on C
    T0 = the moment the second `nca join` returned
    the status read: `nca --json cluster status` on each of the three machines, every 0.5 s, until its own answer has
        exactly the three machine ids as voter_ids and a leader_id that is one of them (limit 30 s after T0)
    three `cluster.deploy(App(..., scale=0))` through the endpoints of the three machines in an order drawn from the
        seed, each after a pause drawn from the seed (0..1 s); each receipt's revision must be above the one before
    the last reads: `cluster.status()` and `cluster.apps.list()` through every endpoint, `nca cluster status` and
        `nca status` (own machine id) on every machine

The expectations are in evidence/COR-011.md and were written before the run. Nothing here logs a key or a token: the
admin key stays in $LIVE_WORK (mode 600, removed after each seed), a join token only in memory. One JSON line per seed
goes to ``seeds.jsonl`` in the output directory, the progress to ``run.log``.
"""
import argparse
import json
import os
import random
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
M = ["m1", "m2", "m3"]
BOUND = 30.0
POLL = 0.5
LOAD_GATE = 8.0
GATE_MAX = 1800
GATE_EVERY = 30
IMAGE = f"{R.REGISTRY}/live/busybox:stable"
OUT = None


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} load={R.load()} {msg}"
    print(line, flush=True)
    with open(os.path.join(OUT, "run.log"), "a") as f:
        f.write(line + "\n")


def loadavg():
    return open("/proc/loadavg").read().split()[:3]


def free_gb_c():
    st = os.statvfs("/mnt/c")
    return st.f_bavail * st.f_frsize / 1e9


def fleet(*args):
    env = dict(os.environ, INSECURE_REG="1")
    r = subprocess.run(["bash", os.path.join(HERE, "fleet3.sh"), *args], capture_output=True, text=True, env=env, timeout=900)
    return r.returncode, (r.stdout + r.stderr)[-400:]


def gate():
    """QUIET.md: wait until the 1-minute load is below 8, checked every 30 s for up to 30 minutes."""
    t0 = time.monotonic()
    while True:
        load = float(loadavg()[0])
        if load < LOAD_GATE:
            return {"waited_s": round(time.monotonic() - t0, 1), "load": load, "ran_anyway": False}
        if time.monotonic() - t0 >= GATE_MAX:
            return {"waited_s": round(time.monotonic() - t0, 1), "load": load, "ran_anyway": True}
        time.sleep(GATE_EVERY)


def own_id(m):
    rc, st = R.nca(m, "status")
    return st["local"]["machine"] if rc == 0 and isinstance(st, dict) else None


def invite_by_sdk(key, inviter, role):
    """machines.invite(role=...) through the endpoint of ``inviter``; the token value stays in memory."""
    rc, out, err = R.sdk(R.ip(inviter), key, f"t = cluster.machines.invite(role={role!r})\nprint(t.value)\nprint(t.scope)")
    lines = out.strip().splitlines()
    if rc or len(lines) != 2:
        return None, None, (err.strip().splitlines() or ["?"])[-1][:300]
    return lines[0], lines[1], None


def poll_machine(m, expected, t0_mono, deadline_mono, res):
    """Until machine m's own `nca cluster status` shows exactly ``expected`` as voters and a leader among them."""
    n = 0
    last = None
    while True:
        n += 1
        rc, st = R.nca(m, "cluster", "status", timeout=30)
        now = time.monotonic()
        if rc == 0 and isinstance(st, dict):
            last = {"voter_ids": st.get("voter_ids"), "leader_id": st.get("leader_id"), "revision": st.get("revision"),
                    "machine_count": st.get("machine_count"), "quorum_available": st.get("quorum_available")}
            if set(st.get("voter_ids", [])) == expected and len(st["voter_ids"]) == len(expected) \
                    and st.get("leader_id") in expected:
                res[m] = {"ok_at_s": round(now - t0_mono, 3), "polls": n, "status": last}
                return
        if now >= deadline_mono:
            res[m] = {"ok_at_s": None, "polls": n, "status": last}
            return
        time.sleep(POLL)


def sdk_deploy(key, m, app_id):
    code = (
        "b = cluster.status()\n"
        "t = time.time()\n"
        f"d = cluster.deploy(App({app_id!r}, image={IMAGE!r}, scale=0, port=None))\n"
        "took = time.time() - t\n"
        "a = cluster.status()\n"
        "print(json.dumps({'before_revision': b.revision, 'before_voters': b.voter_ids, 'before_leader': b.leader_id,\n"
        "                  'receipt_id': d.id, 'receipt_revision': d.revision, 'action': d.action, 'kind': d.kind,\n"
        "                  'took_s': round(took, 3), 'after_revision': a.revision, 'after_voters': a.voter_ids,\n"
        "                  'after_leader': a.leader_id}))\n")
    t0 = time.monotonic()
    rc, out, err = R.sdk(R.ip(m), key, code, timeout=300)
    t1 = time.monotonic()
    rec = {"endpoint": m, "app_id": app_id, "rc": rc, "returned_mono": t1, "call_s": round(t1 - t0, 3)}
    try:
        rec.update(json.loads(out.strip().splitlines()[-1]))
    except (ValueError, IndexError):
        rec["error"] = (err.strip().splitlines() or ["?"])[-1][:300]
    return rec


def sdk_read(key, m):
    code = ("s = cluster.status()\n"
            "print(json.dumps({'voter_ids': s.voter_ids, 'leader_id': s.leader_id, 'revision': s.revision,\n"
            "                  'machine_count': s.machine_count, 'app_count': s.app_count,\n"
            "                  'apps': sorted(a.id for a in cluster.apps.list())}))\n")
    rc, out, err = R.sdk(R.ip(m), key, code, timeout=300)
    try:
        return json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": (err.strip().splitlines() or ["?"])[-1][:300]}


def run_seed(seed, third_role):
    rng = random.Random(seed)
    order = rng.sample(M, 3)
    a, b, c = order
    inviter2 = rng.choice([a, b])
    deploy_order = rng.sample(M, 3)
    pauses = [round(rng.uniform(0, 1.0), 3) for _ in range(3)]
    rec = {"seed": seed, "third_role": third_role, "init": a, "join1": b, "join2": c, "inviter1": a, "inviter2": inviter2,
           "deploy_order": deploy_order, "pauses_s": pauses, "harness_faults": []}
    tag = f"s{seed}"
    # a fresh fleet of three uninitialised machines (not timed)
    for attempt in (1, 2):
        fleet("drop")
        t = time.monotonic()
        rc, tail = fleet("machines", os.path.join(OUT, "fleet.log"))
        rec["fleet_up_s"] = round(time.monotonic() - t, 1)
        if rc == 0:
            break
        rec["harness_faults"].append(f"fleet bring-up attempt {attempt} failed: {tail[-200:]}")
        log(f"seed {seed}: fleet bring-up failed (attempt {attempt})")
    else:
        rec["error"] = "fleet bring-up failed twice"
        return rec
    rec["gate"] = gate()
    rec["uptime_start"] = loadavg()
    rec["time_start_utc"] = time.strftime("%H:%M:%S", time.gmtime())
    ids = {}
    try:
        t = time.monotonic()
        key = R.init_cluster(a, f"cor011-s{seed}", tag=tag)
        rec["init_s"] = round(time.monotonic() - t, 3)
        ids[a] = own_id(a)
        rec["init_machine_id"] = ids[a]
        # first join: controller, invite through the endpoint of the init machine
        tok, scope, err = invite_by_sdk(key, a, "controller")
        rec["invite1"] = {"inviter": a, "scope": scope, "error": err}
        if tok is None:
            rec["error"] = f"invite 1 failed: {err}"
            return rec
        rc, body, took = join_with(b, a, tok)
        rec["join1"] = {"machine": b, "rc": rc, "result": body if isinstance(body, dict) else str(body)[:300], "s": round(took, 3)}
        tok = None
        if rc:
            rec["error"] = "first join failed"
            return rec
        ids[b] = body.get("machine")
        # second join: role of the third machine, invite through the seed's inviter
        tok, scope, err = invite_by_sdk(key, inviter2, third_role)
        rec["invite2"] = {"inviter": inviter2, "scope": scope, "error": err}
        if tok is None:
            rec["error"] = f"invite 2 failed: {err}"
            return rec
        rc, body, took = join_with(c, inviter2, tok)
        t0_mono = time.monotonic()
        t0_wall = time.time()
        tok = None
        rec["join2"] = {"machine": c, "rc": rc, "result": body if isinstance(body, dict) else str(body)[:300], "s": round(took, 3)}
        if rc:
            rec["error"] = "second join failed"
            return rec
        ids[c] = body.get("machine")
        rec["expected_ids"] = sorted(ids.values())
        expected = set(ids.values())
        # the status read
        res = {}
        deadline = t0_mono + BOUND
        threads = [threading.Thread(target=poll_machine, args=(m, expected, t0_mono, deadline, res)) for m in M]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        rec["status_read"] = {m: res[m] for m in M}
        oks = [res[m]["ok_at_s"] for m in M]
        rec["status_all_ok_at_s"] = max(oks) if None not in oks else None
        rec["status_first_ok_at_s"] = min(x for x in oks if x is not None) if any(x is not None for x in oks) else None
        # the deploys, one through each endpoint
        deploys = []
        prev = None
        for m, pause in zip(deploy_order, pauses):
            time.sleep(pause)
            d = sdk_deploy(key, m, f"c11-{seed}-{m}")
            d["returned_at_s"] = round(d.pop("returned_mono") - t0_mono, 3)
            if prev is None:
                prev = d.get("before_revision")
            d["previous_revision"] = prev
            d["above_previous"] = d.get("receipt_revision") is not None and prev is not None and d["receipt_revision"] > prev
            if d.get("receipt_revision") is not None:
                prev = d["receipt_revision"]
            deploys.append(d)
        rec["deploys"] = deploys
        rec["deploys_all_returned_at_s"] = max(d["returned_at_s"] for d in deploys)
        rec["uptime_end_of_window"] = loadavg()
        # the last reads (outside the bound)
        rec["final_sdk"] = {m: sdk_read(key, m) for m in M}
        rec["final_cli"] = {}
        for m in M:
            rc, st = R.nca(m, "cluster", "status")
            rec["final_cli"][m] = {"rc": rc, "voter_ids": st.get("voter_ids") if isinstance(st, dict) else None,
                                   "leader_id": st.get("leader_id") if isinstance(st, dict) else None,
                                   "revision": st.get("revision") if isinstance(st, dict) else None}
        rec["own_ids"] = {m: own_id(m) for m in M}
        rec["apps_expected"] = sorted(f"c11-{seed}-{m}" for m in M)
    finally:
        rec["uptime_end"] = loadavg()
        try:
            os.remove(R.keyfile(tag))
        except OSError:
            pass
    return rec


def join_with(m, peer, token):
    """nca join on m with ``token`` (stdin), peer address of ``peer``: (rc, parsed result, seconds)."""
    args = ["join", "--peer", f"{R.ip(peer)}:7400", "--token-stdin", "--advertise", f"{R.ip(m)}:7400"]
    t = time.monotonic()
    rc, body = R.nca(m, *args, input=(token + "\n").encode())
    took = time.monotonic() - t
    if token in str(body):
        body = "[output held the token: dropped]"
    return rc, body, took


def judge(rec):
    """The expectations of evidence/COR-011.md, as booleans (None where the step never ran)."""
    j = {}
    exp = set(rec.get("expected_ids", []))
    ok_ids = len(exp) == 3 and None not in exp
    j["ids_distinct_3"] = ok_ids
    sr = rec.get("status_read", {})
    j["cli_status_each_machine_within_30s"] = bool(sr) and all(sr[m]["ok_at_s"] is not None and sr[m]["ok_at_s"] <= BOUND for m in M)
    fc = rec.get("final_cli", {})
    j["final_cli_voters_equal_ids"] = bool(fc) and all(fc[m]["voter_ids"] is not None and set(fc[m]["voter_ids"]) == exp
                                                       and len(fc[m]["voter_ids"]) == 3 for m in M)
    j["final_cli_leader_named"] = bool(fc) and all(fc[m]["leader_id"] in exp for m in M)
    j["own_ids_match_join_results"] = bool(rec.get("own_ids")) and set(rec["own_ids"].values()) == exp
    fs = rec.get("final_sdk", {})
    j["final_sdk_voters_equal_ids"] = bool(fs) and all(set(fs[m].get("voter_ids", [])) == exp and len(fs[m].get("voter_ids", [])) == 3 for m in M)
    j["final_sdk_leader_named"] = bool(fs) and all(fs[m].get("leader_id") in exp for m in M)
    dp = rec.get("deploys", [])
    j["three_deploys_returned"] = len(dp) == 3 and all(d.get("receipt_revision") is not None for d in dp)
    j["each_revision_above_previous"] = len(dp) == 3 and all(d.get("above_previous") for d in dp)
    j["deploys_within_30s_of_join2"] = len(dp) == 3 and all(d.get("receipt_revision") is not None and d["returned_at_s"] <= BOUND for d in dp)
    j["apps_listed_on_every_endpoint"] = bool(fs) and all(fs[m].get("apps") == rec.get("apps_expected") for m in M)
    return j


def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", default="1-50")
    ap.add_argument("--third-role", default="controller", choices=["controller", "worker"])
    ap.add_argument("--out", required=True)
    ap.add_argument("--stop-after-min", type=float, default=0, help="start no new seed after this many minutes (0: no limit)")
    args = ap.parse_args()
    OUT = os.path.abspath(args.out)
    os.makedirs(OUT, exist_ok=True)
    lo, _, hi = args.seeds.partition("-")
    seeds = list(range(int(lo), int(hi or lo) + 1))
    start = time.monotonic()
    log(f"start: seeds {seeds[0]}..{seeds[-1]} third role {args.third_role}; uptime {' '.join(loadavg())}; C: free {free_gb_c():.1f} GB")
    for seed in seeds:
        if args.stop_after_min and (time.monotonic() - start) / 60 > args.stop_after_min:
            log(f"stop: {args.stop_after_min} min passed; seeds {seed}.. not started")
            break
        if free_gb_c() < 41:
            log(f"stop: C: free {free_gb_c():.1f} GB, below 41 GB; seeds {seed}.. not started")
            break
        t = time.monotonic()
        try:
            rec = run_seed(seed, args.third_role)
        except Exception as e:  # noqa: BLE001
            rec = {"seed": seed, "error": f"harness exception: {e!r}"[:300]}
        rec["judged"] = judge(rec)
        rec["seed_total_s"] = round(time.monotonic() - t, 1)
        with open(os.path.join(OUT, "seeds.jsonl"), "a") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
        j = rec["judged"]
        log(f"seed {seed}: init {rec.get('init')} join {rec.get('join1')} {rec.get('join2')} status_all_ok_at "
            f"{rec.get('status_all_ok_at_s')} s deploys_done_at {rec.get('deploys_all_returned_at_s')} s "
            f"fails {[k for k, v in j.items() if not v]} error {rec.get('error')} total {rec['seed_total_s']} s "
            f"uptime {' '.join(rec.get('uptime_start', []))} -> {' '.join(rec.get('uptime_end', []))}")
        fleet("drop")
    log(f"done; uptime {' '.join(loadavg())}")


if __name__ == "__main__":
    main()
