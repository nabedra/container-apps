#!/usr/bin/env python3
"""Judge a REC-001 run from the files check.py wrote to OUT (given as the argument; samples-<m>.log,
events-<m>.jsonl, run.json, kills.json, each possibly gzipped). Prints one CHECK line per criterion and
writes result.json. Exit status 1 if a check fails. The same script judges the product and the control."""

import collections
import gzip
import json
import os
import sys

OUT = sys.argv[1]
ALL = ["m1", "m2", "m3", "m4"]
KILLED = ["m1", "m2", "m4"]
ACTIONS = {"create", "start", "die", "stop", "kill", "destroy", "restart", "oom", "pause", "unpause", "rename", "update"}
WATCHED_APPS = ("web/", "db/")
PROXY_OPS = ("proxy", "proxy-dns")
fails = []
result = {}


def opened(name):
    for suffix, fn in (("", open), (".gz", gzip.open)):
        p = os.path.join(OUT, name + suffix)
        if os.path.exists(p):
            return fn(p, "rt")
    raise FileNotFoundError(name)


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    print("CHECK " + json.dumps({"check": name, "ok": bool(ok), **data}, sort_keys=True, default=str), flush=True)


def watched(row):
    return row["alloc"].startswith(WATCHED_APPS) or row["op"] in PROXY_OPS


def load_samples(m):
    samples = collections.OrderedDict()
    footers = {}
    with opened(f"samples-{m}.log") as f:
        for line in f:
            p = line.split()
            if not p:
                continue
            if p[0] == "R" and len(p) == 10:
                samples.setdefault(p[1], []).append({"id": p[2], "state": p[3], "started_at": p[4], "restart_count": p[5],
                                                    "alloc": p[6], "op": p[7], "generation": p[8], "allocated_at": p[9]})
            elif p[0] == "E" and len(p) == 4:
                footers[p[1]] = (float(p[2]), int(p[3]))
    return samples, footers


def main():
    run = json.load(opened("run.json"))
    kills = json.load(opened("kills.json"))
    per_kill = collections.Counter(k["machine"] for k in kills)
    result["seed"] = run["seed"]
    check("every machine got the planned number of kills", all(per_kill[m] == run["kills_per_machine"] for m in KILLED) and not run.get("aborted"),
          kills=dict(per_kill), planned=run["kills_per_machine"], aborted=run.get("aborted"))

    # ---- precondition immediately before every kill
    pre = [k["pre"]["counts"] for k in kills]
    check("docker ps immediately before every kill: at least 4 web/db containers of which at least 2 db",
          bool(pre) and all(p["web"] + p["db"] >= 4 and p["db"] >= 2 for p in pre),
          kills=len(pre), min_web_db=min((p["web"] + p["db"] for p in pre), default=None), min_db=min((p["db"] for p in pre), default=None),
          proxy_containers_by_machine={m: sorted({k["pre"]["counts"]["proxy"] for k in kills if k["machine"] == m}) for m in KILLED})
    api = [k.get("api_ready_here") for k in kills if k.get("api_ready_here")]
    check("API ready pods of the killed machine before every kill (when a voter answers)", all(a["total"] >= 4 and a["db"] >= 2 for a in api),
          kills=len(api), min_total=min((a["total"] for a in api), default=None), min_db=min((a["db"] for a in api), default=None))

    # ---- the supervisor and the restarts
    delays = [k["restart_s"] for k in kills if k.get("restart_s") is not None]
    new_pid = [k for k in kills if k.get("unit_after") and k["unit_after"]["MainPID"] != k["unit_before"]["MainPID"]]
    check("every kill was followed by a new daemon process started by the supervisor, with no restart sent by the test", len(new_pid) == len(kills) and len(delays) == len(kills),
          restarts=len(new_pid), delay_s_min=min(delays, default=None), delay_s_max=max(delays, default=None),
          delay_s_median=sorted(delays)[len(delays) // 2] if delays else None, supervisor=run.get("supervisor"),
          restart_policy={m: (u["Restart"], u["RestartUSec"]) for m, u in run["unit"].items()})
    result["kinds"] = {f"{m}/{kd}": n for (m, kd), n in collections.Counter((k["machine"], k["plan"]["kind"]) for k in kills).items()}
    result["kinds_total"] = dict(collections.Counter(k["plan"]["kind"] for k in kills))
    vs = [k for k in kills if k["plan"]["voters_stopped"]]
    holds = []
    for k in vs:
        h = k.get("hold", [])
        holds.append({"machine": k["machine"], "i": k["i"], "samples": len(h), "pids": sorted({x["pid"] for x in h}), "nrestarts": sorted({x["nrestarts"] for x in h}),
                      "status_ok": sum(1 for x in h if x["status"].get("quorum_available")), "status_failed": sum(1 for x in h if not x["status"].get("quorum_available")),
                      "status_answers": sorted({json.dumps({kk: vv for kk, vv in x["status"].items() if kk in ("error", "quorum_available", "leader_id")}, sort_keys=True) for x in h})[:3],
                      "others_active": sorted({json.dumps(x["others_active"], sort_keys=True) for x in h}),
                      "db_running_min": min((x["db_here"] for x in h), default=None), "db_running_max": max((x["db_here"] for x in h), default=None),
                      "voters_state_at_kill": k.get("voters_state"), "restart_s": k.get("restart_s"), "healthy_after_voters_s": k.get("healthy_s")})
    result["voters_stopped"] = holds
    check("one kill per machine with every other voter stopped; the daemon came back without a voter and stayed up", len(vs) == len(KILLED) and
          all(x["samples"] >= 10 and len(x["pids"]) == 1 and len(x["nrestarts"]) == 1 and x["status_ok"] == 0 and
              all(v == "inactive" for s in x["voters_state_at_kill"].values() for v in [s]) for x in holds),
          holds=holds)

    # ---- samples
    totals = {}
    violations = collections.defaultdict(list)
    one_per_instance_bad = []
    gap_info = {}
    obs = {}
    for m in ALL:
        samples, footers = load_samples(m)
        stamps = list(samples)
        times = [float(s) for s in stamps]
        gaps = [b - a for a, b in zip(times, times[1:])]
        short = [s for s in stamps if footers.get(s, (0, -1))[1] != len(samples[s])]
        gap_info[m] = {"samples": len(stamps), "span_s": round(times[-1] - times[0], 1), "max_gap_s": round(max(gaps), 2), "gaps_over_2s": sum(g > 2 for g in gaps),
                       "gaps_over_1_5s": sum(g > 1.5 for g in gaps), "median_gap_s": round(sorted(gaps)[len(gaps) // 2], 3), "rows_differ_from_footer": len(short)}
        base = {r["id"]: r for r in samples[stamps[0]] if watched(r)}
        base_alloc = collections.Counter(r["alloc"] for r in base.values() if r["alloc"] != "-")
        base_proxy = collections.Counter(r["op"] for r in base.values() if r["op"] in PROXY_OPS)
        totals[m] = {"watched": len(base), "web": sum(1 for r in base.values() if r["alloc"].startswith("web/")),
                     "db": sum(1 for r in base.values() if r["alloc"].startswith("db/")), "proxy": sum(base_proxy.values())}
        obs[m] = len(base) * len(stamps)
        for s in stamps:
            rows = samples[s]
            byid = {r["id"]: r for r in rows}
            for cid, b in base.items():
                r = byid.get(cid)
                if r is None:
                    violations[m].append((s, cid[:12], b["alloc"] if b["alloc"] != "-" else b["op"], "missing"))
                elif r["state"] != "running":
                    violations[m].append((s, cid[:12], b["alloc"] if b["alloc"] != "-" else b["op"], f"state {r['state']}"))
                elif r["started_at"] != b["started_at"]:
                    violations[m].append((s, cid[:12], b["alloc"] if b["alloc"] != "-" else b["op"], "started_at changed"))
                elif r["restart_count"] != b["restart_count"]:
                    violations[m].append((s, cid[:12], b["alloc"] if b["alloc"] != "-" else b["op"], "restart_count changed"))
            seen = collections.Counter(r["alloc"] for r in rows if r["alloc"].startswith(WATCHED_APPS))
            if seen != base_alloc:
                one_per_instance_bad.append((m, s, {a: n for a, n in (seen - base_alloc).items()}, {a: n for a, n in (base_alloc - seen).items()}))
            pr = collections.Counter(r["op"] for r in rows if r["op"] in PROXY_OPS)
            if pr != base_proxy:
                one_per_instance_bad.append((m, s, "proxy", dict(pr)))
        totals[m]["rows_per_sample_max"] = max(len(v) for v in samples.values())
    result["samples"] = gap_info
    result["watched_observations"] = obs
    result["watched"] = totals
    check("samples of every machine about once per second", all(g["max_gap_s"] < 5 and g["gaps_over_2s"] <= 3 for g in gap_info.values()) and all(g["rows_differ_from_footer"] == 0 for g in gap_info.values()),
          **gap_info)
    nviol = {m: len(v) for m, v in violations.items()}
    check("all watched container ids, start times, restart counts and states never change in any sample", not violations,
          watched=totals, violating_rows=nviol, first_violations={m: v[:5] for m, v in violations.items()},
          distinct_containers_violating={m: len({x[1] for x in v}) for m, v in violations.items()})
    check("every watched instance has exactly one container, and the proxy containers stay as they were, in every sample",
          not one_per_instance_bad, bad_samples=len(one_per_instance_bad), first=one_per_instance_bad[:5])

    # samples inside each restart window: from 2 s before the kill to 10 s after the new daemon process started
    window = []
    cache = {m: [float(t) for t in load_samples(m)[0]] for m in KILLED}
    for k in kills:
        lo, hi = k["t_kill"] - 2, k["t_kill"] + (k["restart_s"] or 0) + 10
        window.append(sum(1 for t in cache[k["machine"]] if lo <= t <= hi))
    result["samples_per_restart_window"] = {"min": min(window), "max": max(window), "kills": len(window)}
    print("INFO samples of the killed machine from 2 s before each kill to 10 s after its daemon restarted: " + json.dumps(result["samples_per_restart_window"]))

    # ---- Docker's event stream
    ev_watched = collections.Counter()
    ev_other = collections.Counter()
    ev_total = {}
    ids = {}
    for m in ALL:
        samples, _ = load_samples(m)
        first = samples[list(samples)[0]]
        ids[m] = {r["id"] for r in first if watched(r)}
        churn_ids = {r["id"] for rows in samples.values() for r in rows if r["alloc"].startswith("churn/")}
        n = 0
        with opened(f"events-{m}.jsonl") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                n += 1
                act = e.get("Action", "")
                cid = e.get("id") or e.get("Actor", {}).get("ID")
                if act in ACTIONS and cid in ids[m]:
                    ev_watched[(m, act)] += 1
                elif act in ACTIONS and cid in churn_ids:
                    ev_other[act] += 1
        ev_total[m] = n
    result["activity_errors"] = [(k["machine"], k["i"], k["activity"].get("error")) for k in kills if k["activity"].get("error")]
    result["activity_by_kill"] = [{"machine": k["machine"], "i": k["i"], "kind": k["plan"]["kind"], "offset_s": k["plan"]["offset"], "voters_stopped": k["plan"]["voters_stopped"],
                                   "restart_s": k["restart_s"], **{kk: vv for kk, vv in k["activity"].items() if kk != "kind"}} for k in kills]
    result["events"] = {"total_by_machine": ev_total, "watched": {f"{m}/{a}": n for (m, a), n in ev_watched.items()}, "churn_containers": dict(ev_other)}
    check("Docker event stream: zero die, stop, kill, start, create (or other change) events for watched containers", sum(ev_watched.values()) == 0,
          events_seen=ev_total, watched_events=sum(ev_watched.values()), by_machine_action={f"{m}/{a}": n for (m, a), n in ev_watched.items()},
          events_of_changed_churn_containers=dict(ev_other))

    # ---- the API
    changed = [(k["machine"], k["i"], k["pods_changed"]) for k in kills if k["pods_changed"]]
    check("the activity chosen for each kill ran without error", not result["activity_errors"], errors=result["activity_errors"])
    check("web and db pods: same ids, machines, generations, creation times and ready state after every kill", not changed, kills_with_change=changed[:5])
    final_ok = run.get("final_pods") == run.get("baseline_pods")
    check("web and db pods at the end equal the pods at the start", final_ok, pods=len(run.get("baseline_pods", {})))
    result["cluster_events_of_watched_apps"] = collections.Counter(e["type"] for e in run["cluster_events_of_watched_apps"])
    print("INFO cluster events of web and db during the run: " + json.dumps(dict(result["cluster_events_of_watched_apps"])))

    result["fails"] = fails
    json.dump(result, open(os.path.join(OUT, "result.json"), "w"), indent=1, default=str)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
