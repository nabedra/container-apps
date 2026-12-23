#!/usr/bin/env python3
"""IDM-010 with the repeating fixture: judge the raw data of run.py against expectations.md.

    analyse.py OUT_DIR SEEDS WINDOW     prints and writes summary.json; exit 0 only when every check holds

SEEDS is the number of seeds asked for, WINDOW the length of part B in seconds.
"""
import json
import os
import sys

OUT = os.path.abspath(sys.argv[1])
VOTERS = ["m1", "m2", "m3"]


def load(name):
    with open(os.path.join(OUT, name)) as f:
        return json.load(f)


def committed(status):
    return {"Ready": "ready", "Running": "ready", "Failed": "failed", "Pending": "scheduled", "Scheduled": "scheduled",
            "PullingImage": "scheduled", "Starting": "scheduled"}.get(status)


def status_commands(entries, instance, alloc_at):
    return sorted((e for e in entries if e["instance"] == instance and e["type"] in ("record_status", "release")
                   and e["allocated_at"] in (alloc_at, None)), key=lambda e: e["idx"])


def runs(seq):
    out = []
    for x in seq:
        if not out or out[-1] != x:
            out.append(x)
    return out


def judge(d, forwarded):
    app, ph = d["app"], d["phases"]
    res = {"seed": d["seed"], "machine": d["machine"], "leader": [d["leader_start"], d["leader_end"]],
           "leader_change": d["leader_change"] or None}
    keys = {v: [(e["idx"], e["type"], e["status"], e["confirmed"]) for e in d["log_entries"][v]] for v in VOTERS}
    res["A1_logs_equal"] = keys["m1"] == keys["m2"] == keys["m3"]
    pod = ph["ready"]["pods"][0]
    inst, alloc_at, gen = f"{app}/main/0", int(pod[0].split(":")[2]), pod[4]
    commands = status_commands(d["log_entries"]["m1"], inst, alloc_at)
    # One report = the arrivals in a row with the same pod, generation, machine, allocation and status.
    reports = []
    for e in commands:
        ident = (e["type"], e["status"], e["generation"], e["machine"], e["allocated_at"])
        if not reports or reports[-1]["ident"] != ident:
            reports.append({"ident": ident, "name": "removal" if e["type"] == "release" else e["status"], "indexes": []})
        reports[-1]["indexes"].append(e["idx"])
    # the fixture's own plans, in order, of the reports that make a command (a draining or stopping one makes none)
    planned = [x for x in sorted(d["fixture"], key=lambda x: x["t"]) if x["what"] == "plan" and (x["removed"] or committed(x["status"]))]
    for n, r in enumerate(reports):
        via = ["follower" if i in forwarded else "leader" for i in r["indexes"]]
        r.update({"arrivals": len(via), "follower": via.count("follower"), "leader": via.count("leader"), "via": via})
        r["planned"] = planned[n]["sends"] if n < len(planned) else None
        del r["ident"]
    # For information only: do the voters' ways of the further arrivals equal the ways the fixture says it sent them?
    lines = sorted(d["fixture"], key=lambda x: x["t"])
    for r, p in zip(reports, planned):
        sends = [x["rest"] for x in lines if x["what"].startswith("send") and x["nth"] == p["nth"] and x["rest"].endswith("acked")]
        meant = ["follower" if x.split("to=")[1].split(" ")[0] not in x.split("leader=")[1].split(" ")[0] else "leader" for x in sends]
        r["agrees_with_fixture"] = r["arrivals"] == p["sends"] and r["via"][1:] == meant
    res["reports"] = reports
    main = [r["name"] for r in reports if r["name"] in ("Ready", "Failed", "removal")]
    res["A2_reports_present"] = main == ["Ready", "Failed", "Ready", "removal"]
    res["A2_in_range"] = all(2 <= r["arrivals"] <= 4 for r in reports)
    res["A3_both_ways"] = all(r["follower"] > 0 and r["leader"] > 0 for r in reports)
    # A4: events, on each voter
    pick = ("pod.ready", "pod.failed", "pod.stopped")
    seqs = {v: [r.split("|")[1] for r in ph["stopped"]["events"][v] if r.split("|")[1] in pick] for v in VOTERS}
    res["events_seen"] = seqs
    res["A4_events_once"] = all(s == ["pod.ready", "pod.failed", "pod.ready", "pod.stopped"] for s in seqs.values())
    res["A4_midway"] = all(
        [r.split("|")[1] for r in ph[p]["events"][v] if r.split("|")[1] in pick] == want
        for p, want in (("ready", ["pod.ready"]), ("failed", ["pod.ready", "pod.failed", "pod.ready"])) for v in VOTERS)
    # A5: apps.pods through each voter
    quiet = [(ph["ready"]["t_done"], ph["failed"]["kill"]["t"]), (ph["failed"]["t_done"], ph["stopped"]["t0"])]
    a5 = {}
    for v in VOTERS:
        states, bad, n, gens = [], [], 0, set()
        for t, pods in d["samples"][v]:
            mine = [p for p in pods if p[0].startswith(app)]
            gens.update(p[4] for p in mine)
            state = "gone" if not mine else ("ready" if mine[0][2] == "ready" and mine[0][3] else "failed" if mine[0][2] == "failed" else "other")
            states.append(state)
            for lo, hi in quiet:
                if lo + 0.3 <= t < hi - 0.3:
                    n += 1
                    if not (len(mine) == 1 and state == "ready" and mine[0][4] == gen):
                        bad.append([round(t - lo, 2), mine])
        seen = runs(states)
        a5[v] = {"runs": seen, "ready_runs": seen.count("ready"), "failed_runs": seen.count("failed"), "quiet_samples": n,
                 "quiet_deviations": bad[:5], "generations": sorted(gens),
                 "ok": seen.count("ready") == 2 and seen.count("failed") == 1 and seen[-1] == "gone" and n > 0 and not bad and gens == {gen}}
    res["A5"] = a5
    res["A5_pods_once"] = all(x["ok"] for x in a5.values())
    # A6: allocation rows against the model of the committed status
    a6 = True
    for p in ("ready", "failed"):
        status, at = None, None
        upto = max(int(r.split("|")[6]) for v in VOTERS for r in ph[p]["alloc"][v]) if all(ph[p]["alloc"][v] for v in VOTERS) else 0
        for e in commands:
            if e["type"] != "record_status" or e["idx"] > upto:
                continue
            c = committed(e["status"])
            if c is not None and c != status:
                status, at = c, e["idx"]
        for v in VOTERS:
            got = [x.split("|") for x in ph[p]["alloc"][v] if x.startswith(inst + "|")]
            a6 = a6 and len(got) == 1 and got[0][5] == status and int(got[0][6]) == at
    res["A6_alloc_rows"] = a6
    res["A7_removed"] = all(not ph["stopped"]["alloc"][v] for v in VOTERS) and all(s.count("pod.stopped") == 1 for s in seqs.values())
    res["terms_leaders"] = sorted({x["rest"].split("leader=")[1].split(" ")[0] for x in d["fixture"] if "leader=" in x["rest"]})
    return res


def part_b(window):
    d = load("part-b.json")
    r = {"load": [d["load_start"], d["load_end"]], "leader": [d["leader_before"], d["leader_at_start"], d["leader_at_end"]],
         "binaries": sorted(set(d["binary_sha256"].values())), "window_s": round(d["t1"] - d["t0"], 1)}
    r["B1_resync"] = all(v["read_back"] == {"secs": 5, "nanos": 0} and v["other_keys_unchanged"] for v in d["resync"].values()) and len(d["resync"]) == 5
    r["B2_events_in_window"] = {m: len(x) for m, x in d["events_after"].items()}
    r["B2_event_types"] = {m: sorted({y.split("|")[1] for y in x}) for m, x in d["events_after"].items()}
    r["B2_ok"] = all(not x for x in d["events_after"].values()) and r["window_s"] >= window
    base = {p[0]: (p[2], p[3], p[4]) for p in d["pods_at_start"]}
    dev, n, errors = [], 0, 0
    for s in d["samples"]:
        for v, pods in s["pods"].items():
            if isinstance(pods, str):
                errors += 1
                continue
            n += 1
            if {p[0]: (p[2], p[3], p[4]) for p in pods} != base:
                dev.append([s["t"], v, pods])
    r["B3_pods"] = {"pods": len(base), "samples": n, "read_errors": errors, "deviations": dev[:5], "ok": not dev and n > 0 and len(base) == 5}
    r["B3_alloc_equal"] = d["alloc_start"] == d["alloc_end"]
    per = {}
    for e in d["entries"]:
        if e["type"] == "record_status" and e["status"] == "Ready" and d["t0"] <= e["at"] / 1000 < d["t1"]:
            per[e["instance"]] = per.get(e["instance"], 0) + 1
    r["B4_ready_reports_per_pod"] = sorted(per.values())
    r["B4_ok"] = len(per) == len(base) and min(per.values(), default=0) >= int(window / 7.5)
    r["ok"] = r["B1_resync"] and r["B2_ok"] and r["B3_pods"]["ok"] and r["B3_alloc_equal"] and r["B4_ok"]
    return r


def main():
    want, window = int(sys.argv[2]), int(sys.argv[3])
    raw_forwarded = load("forwarded.json")
    forwarded = {i for x in raw_forwarded.values() for i in x}
    seeds, errors = [], []
    for name in sorted(os.listdir(OUT)):
        if name.startswith("seed-") and name.endswith(".json"):
            try:
                seeds.append(judge(load(name), forwarded))
            except Exception as e:  # noqa: BLE001
                errors.append(f"{name}: {type(e).__name__}: {e}")
        elif name.endswith(".error"):
            errors.append(f"{name}: {open(os.path.join(OUT, name)).read().strip()}")
    checks = ["A1_logs_equal", "A2_reports_present", "A2_in_range", "A3_both_ways", "A4_events_once", "A4_midway", "A5_pods_once", "A6_alloc_rows", "A7_removed"]
    agg = {"seeds_asked": want, "seeds_judged": len(seeds)}
    for c in checks:
        agg[c] = sum(bool(s[c]) for s in seeds)
    reports = [r for s in seeds for r in s["reports"]]
    hist, by_name = {}, {}
    for r in reports:
        hist[r["arrivals"]] = hist.get(r["arrivals"], 0) + 1
        x = by_name.setdefault(r["name"], {"reports": 0, "in_2_to_4": 0, "both_ways": 0, "arrivals": 0, "follower": 0, "leader": 0, "as_planned": 0})
        x["reports"] += 1
        x["in_2_to_4"] += 2 <= r["arrivals"] <= 4
        x["both_ways"] += r["follower"] > 0 and r["leader"] > 0
        x["arrivals"] += r["arrivals"]
        x["follower"] += r["follower"]
        x["leader"] += r["leader"]
        x["as_planned"] += r["arrivals"] == r["planned"]
    agg["reports"] = len(reports)
    agg["ways_agree_with_fixture_lines"] = sum(bool(r.get("agrees_with_fixture")) for r in reports)
    agg["arrivals_histogram"] = dict(sorted(hist.items()))
    agg["by_report"] = by_name
    agg["seeds_failing"] = {c: [s["seed"] for s in seeds if not s[c]] for c in checks if any(not s[c] for s in seeds)}
    agg["leader_changes"] = [s["leader_change"] for s in seeds if s["leader_change"]]
    agg["forwarded_lines_per_voter"] = {v: len(x) for v, x in raw_forwarded.items()}
    summary = {"aggregate": agg, "errors": errors, "seeds": seeds}
    ok_a = len(seeds) == want and not errors and all(agg[c] == want for c in checks) and any(c.get("new") for c in agg["leader_changes"])
    summary["part_a_ok"] = ok_a
    if os.path.exists(os.path.join(OUT, "part-b.json")):
        summary["part_b"] = part_b(window)
    with open(os.path.join(OUT, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1)
    print("RESULT part A", "holds" if ok_a else "does not hold")
    print(json.dumps(agg))
    if "part_b" in summary:
        print("RESULT part B", "holds" if summary["part_b"]["ok"] else "does not hold")
        print(json.dumps(summary["part_b"])[:3000])
    for e in errors[:20]:
        print("RESULT error", e)
    sys.exit(0 if ok_a and summary.get("part_b", {}).get("ok") else 1)


if __name__ == "__main__":
    main()
