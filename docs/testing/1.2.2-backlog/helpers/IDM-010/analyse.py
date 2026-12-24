#!/usr/bin/env python3
"""IDM-010: judge the raw data of run.py against the expectations in expectations.md (written before the runs).

    analyse.py OUT_DIR    prints a summary and writes OUT_DIR/summary.json

Part A (per seed s, the data of seed-NN.json): the log of the three voters is read whole at the end of the seed.
  A1  the three voters' logs hold the same status commands about the app (idx, type, status, confirmed).
  A2  the ready report (record_status Ready of the pod, in the window of the ready phase), the failed report (Failed,
      window of the failed phase) and the confirmed release (window of the stopped phase) each arrived 2 to 4 times.
  A3  among the posts that carried those arrivals (bpftrace of the machine's status sender), the voters named
      include the leader and a follower.
  A4  per pod, the events pod.ready, pod.failed, pod.stopped of the app, in order, are exactly
      ready, failed, ready, stopped (one transition each), on each of the three voters, and the counts in the middle of
      the run (end of the ready phase: 1 ready; end of the failed phase: 1 failed, 2 ready) are as written.
  A5  apps.pods(app): in the quiet interval after the pod is ready (to the kill) and after it is ready again (to the
      removal) every sample says state ready, ready true, the same generation; the generation never changes.
  A6  the allocation row (status, changed_at) at the end of the ready phase and of the failed phase is the one the
      model of RecordStatus gives: changed_at is the index of the last status command that changed the committed
      status; a repeated command moves nothing.
  A7  after the stopped phase the pod is gone and pod.stopped appeared once.
Part B (part-b.json):
  B1  resync_interval reads back 5 s on all five machines, no other key changed.
  B2  0 events of any type with seq above the cursor taken after the first ready transitions, on each voter, in 300 s.
  B3  the pods of the app: every sample the same (state ready, ready, generation); allocation rows (status,
      changed_at) at the start equal those at the end.
  B4  at least 40 ready reports per pod were committed as log entries in the window (the resync replays them).
"""
import json
import os
import statistics
import sys

OUT = os.path.abspath(sys.argv[1])
VOTER_IPS = {"172.31.240.11": "m1", "172.31.240.12": "m2", "172.31.240.13": "m3"}


def load(name):
    with open(os.path.join(OUT, name)) as f:
        return json.load(f)


def committed(status):
    if status in ("Ready", "Running"):
        return "ready"
    if status == "Failed":
        return "failed"
    if status in ("Pending", "Scheduled", "PullingImage", "Starting"):
        return "scheduled"
    return None


def posts_of(m, clocks):
    """[(wall time, voter machine)] of the posts of the machine's status sender (bpftrace). ``clocks``: {tag: {machine:
    clocks}}; a tag names the trace files of one go (``trace-m4.txt`` for the first, ``trace-m4<tag>.txt``)."""
    out = []
    for tag, per in clocks.items():
        c = per[m]
        off = c["t_wall"] - c["t_mono"] / 1e9
        last = None
        path = os.path.join(OUT, f"trace-{m}{tag}.txt")
        if not os.path.exists(path):
            continue
        for line in open(path):
            p = line.split()
            if len(p) < 2:
                continue
            t = int(p[0]) / 1e9 + off
            if p[1] == "persist":
                last = t
            elif p[1] == "peer" and last is not None and t - last < 0.01:
                out.append((last, VOTER_IPS.get(p[2], p[2])))
                last = None
    return sorted(out)


def seed_judge(path, clocks):
    d = json.load(open(path))
    plan = d["plan"]
    m = plan["machines"][0]
    app = plan["app"]
    ph = d["phases"]
    res = {"seed": plan["seed"], "machine": m, "k": {p: plan["k"][p][m] for p in plan["k"]}, "load": [d["load_start"], d["load_end"]],
           "leader": [d["leader_start"], d["leader_end"]]}
    # A1: the three logs agree
    keyset = {v: sorted((e["idx"], e["type"], e["instance"], e["status"], e["confirmed"]) for e in d["log_entries"][v]) for v in d["log_entries"]}
    res["A1_logs_equal"] = keyset["m1"] == keyset["m2"] == keyset["m3"]
    entries = d["log_entries"]["m1"]
    pod = ph["ready"]["pods"][0]
    inst = f"{app}/main/0"
    alloc_at = int(pod[0].split(":")[2])
    gen = pod[4]
    mine = [e for e in entries if e["instance"] == inst and (e["allocated_at"] in (alloc_at, None))]
    win = {p: (ph[p]["t0"], ph[p]["t1"]) for p in ph}

    def in_win(e, p):
        return win[p][0] <= e["at"] / 1000 < win[p][1]

    ready = [e for e in mine if e["type"] == "record_status" and e["status"] == "Ready" and in_win(e, "ready")]
    failed = [e for e in mine if e["type"] == "record_status" and e["status"] == "Failed" and in_win(e, "failed")]
    ready2 = [e for e in mine if e["type"] == "record_status" and e["status"] == "Ready" and in_win(e, "failed")]
    stopped = [e for e in mine if e["type"] == "release" and e["confirmed"] and in_win(e, "stopped")]
    res["arrivals"] = {"ready": len(ready), "failed": len(failed), "ready_after_restart": len(ready2), "stopped": len(stopped)}
    res["A2_each_2_to_4"] = {"ready": 2 <= len(ready) <= 4, "failed": 2 <= len(failed) <= 4, "stopped": 2 <= len(stopped) <= 4}
    # A3: the voters the posts went to
    posts = posts_of(m, clocks)
    leader = d["leader_start"]
    via = {}
    for name, group in (("ready", ready), ("failed", failed), ("stopped", stopped)):
        voters = []
        for e in sorted(group, key=lambda x: x["idx"]):
            t = e["at"] / 1000
            cand = [(tp, v) for tp, v in posts if tp <= t + 0.05 and t - tp < 3.0]
            voters.append(cand[-1][1] if cand else "?")
        via[name] = voters
    res["via"] = via
    res["A3_leader_and_follower"] = {n: (leader in v and any(x not in (leader, "?") for x in v)) for n, v in via.items()}
    # A4: events
    seqs = {}
    for v in lib_voters():
        rows = ph["stopped"]["events"][v]
        seqs[v] = [(int(r.split("|")[0]), r.split("|")[1]) for r in rows if r.split("|")[1] in ("pod.ready", "pod.failed", "pod.stopped")]
    expect = ["pod.ready", "pod.failed", "pod.ready", "pod.stopped"]
    res["events_seen"] = {v: [t for _, t in seqs[v]] for v in seqs}
    res["A4_events_exact"] = all([t for _, t in seqs[v]] == expect for v in seqs) and len({tuple(seqs[v]) for v in seqs}) == 1

    def types_at(p):
        return [r.split("|")[1] for r in ph[p]["events"]["m1"] if r.split("|")[1] in ("pod.ready", "pod.failed", "pod.stopped")]
    res["A4_midway"] = {"ready_phase": types_at("ready") == ["pod.ready"], "failed_phase": types_at("failed") == ["pod.ready", "pod.failed", "pod.ready"]}
    # A5: the pods API
    samples = d["samples"]
    t_kill = ph["failed"]["kill"]["t"]
    quiet = [(ph["ready"]["t_pods_ready"], t_kill), (ph["failed"]["t_pods_ready"], ph["stopped"]["t0"])]
    bad, n = [], 0
    gens = set()
    for t, pods in samples:
        for p in pods:
            if p[0].startswith(app):
                gens.add(p[4])
        for lo, hi in quiet:
            if lo + 0.5 <= t < hi - 0.5:
                n += 1
                if not (len(pods) == 1 and pods[0][2] == "ready" and pods[0][3] is True and pods[0][4] == gen):
                    bad.append((round(t - lo, 2), pods))
    res["A5_pods_stable"] = {"samples_in_quiet_intervals": n, "deviations": bad[:5], "ok": n > 0 and not bad, "generations_seen": sorted(gens)}
    # A6: allocation rows against the model
    def model(upto):
        c, at = None, None
        for e in sorted([x for x in mine if x["type"] == "record_status" and x["at"] / 1000 < upto], key=lambda x: x["idx"]):
            cs = committed(e["status"])
            if cs is None:
                continue
            if cs != c:
                c, at = cs, e["idx"]
        return c, at

    a6 = {}
    for p in ("ready", "failed"):
        c, at = model(ph[p]["t1"])
        rows = {v: [r.split("|") for r in ph[p]["alloc"][v] if r.startswith(inst)] for v in ph[p]["alloc"]}
        ok = all(len(r) == 1 and r[0][5] == c and int(r[0][6]) == at for r in rows.values())
        a6[p] = {"model": [c, at], "rows": {v: [(x[5], int(x[6])) for x in r] for v, r in rows.items()}, "ok": ok}
    res["A6_allocation_rows"] = a6
    # A7
    res["A7_stopped"] = {"pod_gone": ph["stopped"].get("gone_error") is None, "alloc_rows_after": {v: len(ph["stopped"]["alloc"][v]) for v in ph["stopped"]["alloc"]},
                         "pod_stopped_events": [t for _, t in seqs["m1"]].count("pod.stopped")}
    res["dropped_total"] = d.get("dropped_total")
    return res


def lib_voters():
    return ["m1", "m2", "m3"]


def part_b():
    d = load("part-b.json")
    r = {"load": [d["load_start"], d["load_end"]], "leader": [d["leader_before"], d["leader_at_start"], d["leader_at_end"]]}
    r["B1_resync"] = {m: (v["read_back"] == {"secs": 5, "nanos": 0} and v["other_keys_unchanged"]) for m, v in d["resync"].items()}
    ev = {m: [x for x in rows] for m, rows in d["events_after"].items()}
    r["B2_events_in_window"] = {m: len(rows) for m, rows in ev.items()}
    r["B2_event_types"] = {m: sorted({x.split("|")[1] for x in rows}) for m, rows in ev.items()}
    r["B2_ok"] = all(len(rows) == 0 for rows in ev.values())
    first = d["pods_at_start"]
    base = {p[0]: (p[2], p[3], p[4]) for p in first}
    dev = []
    n = 0
    for s in d["samples"]:
        if "pods" not in s:
            dev.append(s)
            continue
        n += 1
        got = {p[0]: (p[2], p[3], p[4]) for p in s["pods"]}
        if got != base:
            dev.append({"t": s["t"], "pods": s["pods"]})
    r["B3_pods"] = {"samples": n, "deviations": dev[:5], "ok": not dev and n > 0, "pods": len(base)}
    r["B3_alloc_equal"] = d["alloc_start"] == d["alloc_end"]
    per = {}
    for e in d["entries"]:
        if e["type"] == "record_status" and e["status"] == "Ready" and d["t0"] <= e["at"] / 1000 < d["t1"]:
            per[e["instance"]] = per.get(e["instance"], 0) + 1
    r["B4_ready_reports_committed_per_pod"] = per
    vals = list(per.values()) or [0]
    r["B4_min_median_max"] = [min(vals), statistics.median(vals), max(vals)]
    r["B4_ok"] = len(per) == len(base) and min(vals) >= 40
    r["window_s"] = round(d["t1"] - d["t0"], 1)
    return r


def main():
    clocks = {}
    for n in sorted(os.listdir(OUT)):
        if n.startswith("trace-clocks") and n.endswith(".json"):
            clocks[n[len("trace-clocks"):-len(".json")]] = load(n)
    summary = {"seeds": [], "errors": []}
    names = sorted(n for n in os.listdir(OUT) if n.startswith("seed-") and n.endswith(".json"))
    for n in names:
        try:
            summary["seeds"].append(seed_judge(os.path.join(OUT, n), clocks))
        except Exception as e:  # noqa: BLE001
            summary["errors"].append(f"{n}: {type(e).__name__}: {e}")
    for n in sorted(x for x in os.listdir(OUT) if x.endswith(".error")):
        summary["errors"].append(f"{n}: {open(os.path.join(OUT, n)).read().strip()}")
    seeds = summary["seeds"]
    agg = {"seeds_judged": len(seeds)}
    if seeds:
        agg["A1_logs_equal"] = sum(s["A1_logs_equal"] for s in seeds)
        for t in ("ready", "failed", "stopped"):
            agg[f"A2_{t}_2_to_4"] = sum(s["A2_each_2_to_4"][t] for s in seeds)
            agg[f"A3_{t}_leader_and_follower"] = sum(s["A3_leader_and_follower"][t] for s in seeds)
            hist = {}
            for s in seeds:
                a = s["arrivals"][t]
                hist[a] = hist.get(a, 0) + 1
            agg[f"arrivals_{t}_histogram"] = dict(sorted(hist.items()))
        agg["A2_all_three_in_range"] = sum(all(s["A2_each_2_to_4"].values()) for s in seeds)
        agg["A4_events_exact"] = sum(s["A4_events_exact"] for s in seeds)
        agg["A4_midway_ok"] = sum(all(s["A4_midway"].values()) for s in seeds)
        agg["A5_pods_stable"] = sum(s["A5_pods_stable"]["ok"] for s in seeds)
        agg["A6_alloc_rows"] = sum(all(v["ok"] for v in s["A6_allocation_rows"].values()) for s in seeds)
        agg["A7_stopped"] = sum(s["A7_stopped"]["pod_gone"] and s["A7_stopped"]["pod_stopped_events"] == 1 and all(v == 0 for v in s["A7_stopped"]["alloc_rows_after"].values()) for s in seeds)
        agg["leader_changed_in_seed"] = sum(s["leader"][0] != s["leader"][1] for s in seeds)
    summary["aggregate"] = agg
    if os.path.exists(os.path.join(OUT, "part-b.json")):
        summary["part_b"] = part_b()
    with open(os.path.join(OUT, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1)
    print(json.dumps(agg, indent=1))
    if "part_b" in summary:
        print(json.dumps(summary["part_b"], indent=1)[:3000])
    for e in summary["errors"][:10]:
        print("ERROR", e)


if __name__ == "__main__":
    main()
