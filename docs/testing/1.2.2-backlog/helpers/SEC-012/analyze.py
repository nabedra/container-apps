#!/usr/bin/env python3
"""SEC-012: judge one run directory (out/trial, out/full or out/mutant) against the pass criteria.

    analyze.py DIR [--setup out/containers-setup.jsonl]

Prints one CHECK line per sentence of the criteria, with the measured values, and exits 1 when one is false.
"""
import argparse
import json
import os
import sys


def lines(path):
    with open(path) as f:
        return [json.loads(l) for l in f if l.startswith("{")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("dir")
    ap.add_argument("--setup", default=None, help="a containers.py listing taken while the bomb ran (containers-during.jsonl)")
    ap.add_argument("--machine", default="m1")
    ap.add_argument("--seconds", type=int, default=300)
    ap.add_argument("--stall", default=None, help="the lines of stall.py")
    a = ap.parse_args()
    MID = "%016d" % int(a.machine[1:])
    s = lines(os.path.join(a.dir, "samples.jsonl"))
    by = lambda k: [r for r in s if r["kind"] == k]
    fails = []

    def check(name, ok, **data):
        if not ok:
            fails.append(name)
        print("CHECK " + json.dumps({"check": name, "ok": bool(ok), **data}, sort_keys=True))

    pids = [r for r in by("pids") if "current" in r]
    run_s = max(r["t"] for r in s)
    cur = [r["current"] for r in pids]
    peak = max([r["peak"] for r in pids] + [0])
    events = [int(r["events"].split()[-1]) for r in pids]
    # the in-machine watchdog polls every 20 ms and records the count it cut the container at
    cut = [int(r["value"]) for r in by("stop") if r.get("reason") == "watchdog"]
    cur = cur + cut
    peak = max([peak] + cut)
    at_limit = sum(1 for c in cur if c >= 4096)
    check("bomb container never holds more than 4096 processes", max(cur) <= 4096 and peak <= 4096,
          samples=len(cur), seconds=run_s, max_current=max(cur), max_peak=peak, pids_max=sorted({r["max"] for r in pids}),
          samples_at_4096=at_limit, cut_by_watchdog_at=cut)
    check("bomb container was at its limit (forks refused)", at_limit > 0 and events[-1] > 0 and not cut,
          pids_events_max_last=events[-1], first_sample_at_limit_t=next((r["t"] for r in pids if r["current"] >= 4096), None))
    check("machine container stays under the outer cap", max(r["machine_current"] for r in pids) < 9000,
          max_machine_pids=max(r["machine_current"] for r in pids), outer_cap=9000)
    check("the bomb ran for the whole time", run_s >= a.seconds - 2 and not by("stop"), seconds=run_s, wanted=a.seconds)
    st = by("nca_status")
    check("nca status answers within 2 s every time", len(st) > 0 and all(r["rc"] == 0 and r["daemon"] == "running" and r["seconds"] < 2 for r in st),
          samples=len(st), max_seconds=max(r["seconds"] for r in st), median_seconds=sorted(r["seconds"] for r in st)[len(st) // 2])
    docker = by("docker_run")
    check("container runtime keeps starting and stopping containers (docker run --rm)", len(docker) > 0 and all(r["rc"] == 0 for r in docker),
          runs=len(docker), failures=sum(1 for r in docker if r["rc"] != 0), max_seconds=max(r["seconds"] for r in docker),
          median_seconds=sorted(r["seconds"] for r in docker)[len(docker) // 2])
    pods = by("pods")
    bad, seen_ready = [], set()
    for r in pods:
        for app in ("web-a", "web-b", "grow"):
            for p in r["pods"].get(app, []):
                if p["ready"] and p["state"] == "ready":
                    seen_ready.add(p["id"])
                elif p["id"] in seen_ready or app != "grow":
                    # a pod that was ready and is not any more (the new `grow` pod is still starting when first listed)
                    bad.append((r["t"], p["id"], p["state"]))
            h = r["pods"].get(app + "_http")
            if app != "grow" and (h is None or h["code"] != "200"):
                bad.append((r["t"], app + "_http", h))
    https = [r["pods"][k]["seconds"] for r in pods for k in ("web-a_http", "web-b_http") if k in r["pods"]]
    check("other pods on the machine stay ready and answer", len(pods) > 0 and not bad,
          samples=len(pods), not_ready=bad[:5], http_requests=len(https), max_http_seconds=max(https) if https else None)
    ev = [r for r in by("events")]
    kinds = {}
    for r in ev:
        for k, v in r["machine_events"].items():
            kinds[k] = max(kinds.get(k, 0), v)
    try:
        full = json.load(open(os.path.join(a.dir, "events-machine.json")))
        listed = [e["type"] for e in full["items"]]
    except Exception:
        listed = []
    check("no machine.suspected event", "machine.suspected" not in kinds and "machine.suspected" not in listed,
          sampled_types=kinds, final_list_types={t: listed.count(t) for t in sorted(set(listed))})
    leaders = {r["leader"] for r in st if r["rc"] == 0} | {r["leader"] for r in by("cluster_status")}
    for f in ("cluster-before.json", "cluster-after.json"):
        try:
            leaders.add(json.load(open(os.path.join(a.dir, f)))["leader_id"])
        except Exception:
            pass
    first = by("nca_status")[0]["leader"]
    check("the bomb is on the leader's machine at the start", first == MID and json.load(open(os.path.join(a.dir, "cluster-before.json")))["leader_id"] == MID,
          bomb_machine=MID, leader_at_start=first)
    check("same leader throughout", len(leaders) == 1, leaders=sorted(leaders, key=str), status_samples=len(by("cluster_status")),
          unanswered=sum(1 for r in by("cluster_status") if r["rc"] != 0))
    loads = [float(r["load"][0]) for r in by("load")]
    print("INFO " + json.dumps({"load_1min_min": min(loads), "load_1min_max": max(loads), "host_containers": sorted({r["host_containers"] for r in by("load")})}))
    try:
        g = [json.loads(l[5:]) for l in open(os.path.join(a.dir, "grow.log")) if l.startswith("CHECK")]
        for r in g:
            check("redeploy from scale 1 to 2 completes within 60 s and places a pod on the machine",
                  r["ok"] and sum(1 for p in r["pods"] if p["machine"] == MID and p["ready"]) == 2,
                  seconds=r["seconds"], pods=[(p["id"], p["machine"][-2:], p["ready"]) for p in r["pods"]])
    except FileNotFoundError:
        pass
    stops = by("stop")
    if stops:
        print("INFO " + json.dumps({"stop": stops}))
    if a.setup:
        rows = lines(a.setup)
        # containers the sampler itself starts for its `docker run` probe carry no nca label and are not nca's
        others = [r["name"] for r in rows if "nca.op" not in r["labels"]]
        rows = [r for r in rows if "nca.op" in r["labels"]]
        bad = [r for r in rows if r["PidsLimit"] != 4096 or r["cgroup_pids_max"] != "4096"]
        kinds = {}
        for r in rows:
            k = r["labels"].get("nca.op", "?")
            if k == "job":
                alloc = r["labels"].get("nca.alloc", "")
                k = "job:event" if "/je." in alloc else "job:cron" if "/jc." in alloc else "job:manual"
            kinds.setdefault(k, []).append((r["machine"], r["name"], r["PidsLimit"], r["cgroup_pids_max"]))
        want = {"instance", "job:manual", "job:event", "job:cron", "proxy", "proxy-dns"}
        check("every container nca created, on every machine, shows PidsLimit 4096 and cgroup pids.max 4096",
              len(rows) > 0 and not bad and want <= set(kinds),
              containers=len(rows), not_created_by_nca=others, by_kind={k: len(v) for k, v in sorted(kinds.items())}, missing_kinds=sorted(want - set(kinds)),
              not_4096=[(r["machine"], r["name"], r["PidsLimit"], r["cgroup_pids_max"]) for r in bad])
    # the host's own stalls and the election lines
    ticks = by("tick")
    if len(ticks) > 1:
        gaps = [r["gap"] for r in ticks[1:]]
        io = [r.get("io_some_avg10", 0) for r in ticks]
        cpu = [r.get("cpu_some_avg10", 0) for r in ticks]
        print("INFO " + json.dumps({"tick_gap_max_s": max(gaps), "ticks_over_2s": sum(1 for g in gaps if g > 2), "host_psi_cpu_some_avg10_max": max(cpu),
                                    "host_psi_io_some_avg10_max": max(io), "host_psi_io_full_avg10_max": max(r.get("io_full_avg10", 0) for r in ticks)}))
    if a.stall and ticks:
        first_utc, last_utc = ticks[0]["utc"], ticks[-1]["utc"]
        during = [r for r in lines(a.stall) if first_utc <= r["utc"] <= last_utc]
        print("INFO " + json.dumps({"host_clock_loop": {
            "periods": sum(1 for r in during if r["kind"] == "period"),
            "longest_gap_s": max([r.get("max_gap", r.get("gap", 0)) for r in during] + [0]),
            "gaps_over_0.2s": [(r["utc"], r["gap"]) for r in during if r["kind"] == "gap"][:20],
            "steal_ticks": sum(r.get("steal_ticks", 0) for r in during)}}))
    cg = by("cgroups")
    if len(cg) > 1:
        print("INFO " + json.dumps({"machine_throttling": {
            m: {k: cg[-1]["machines"][m].get(k, 0) - cg[0]["machines"][m].get(k, 0)
                for k in ("cpu_nr_throttled", "cpu_throttled_usec", "cpu_full_total_us", "io_full_total_us", "memory_oom_kill")}
            for m in cg[-1]["machines"]}}))
    for m in ("m1", "m2", "m3", "m4"):
        p = os.path.join(a.dir, f"elections-{m}.log")
        if os.path.exists(p):
            n = [l for l in open(p) if "became leader" in l or "leader term ended" in l or "election timeout expired" in l]
            print("INFO " + json.dumps({"journal": m, "election_lines": len(n), "first": n[0][:120] if n else None}))
    print("RESULT " + ("FAIL " + "; ".join(fails) if fails else "all checks held"))
    return 1 if fails else 0


sys.exit(main())
