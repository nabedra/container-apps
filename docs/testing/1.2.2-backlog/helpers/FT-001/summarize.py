#!/usr/bin/env python3
"""Print one table row per round from the CHECK lines of analysis.log (or analysis-control.log).
Usage: summarize.py analysis.log"""

import collections
import json
import sys
import time

rows = collections.OrderedDict()
for line in open(sys.argv[1]):
    if not line.startswith("CHECK "):
        continue
    d = json.loads(line[6:])
    rows.setdefault(d["round"], []).append(d)
print("| round | kill (UTC) | pre: pods / route | daemon: lines, max gap | containers: samples x watched = observations, bad | events | probes: ticks, 200 of all, proxy | landed |")
print("|---|---|---|---|---|---|---|---|")
tot = collections.Counter()
for rid, cs in rows.items():
    if rid == "run":
        continue
    by = {c["check"].split(" ")[0] + c["check"].split(" ")[1]: c for c in cs}
    pre = cs[0]
    dm = cs[1]
    ct = cs[2]
    ev = cs[3]
    pr = cs[4]
    ld = cs[5]
    tk = dm["kill"]["t_before"]
    ts = time.strftime("%H:%M:%S", time.gmtime(tk))
    route = ("route 3/3 + " + ",".join(sorted(set(pre["proxy_probe_last3_before_kill"]))) + " in the last 3 s") if pre["has_ingress_proxy"] else "no ingress proxy"
    tot["observations"] += ct["observations"]
    tot["probes"] += pr["probes"]
    tot["proxy"] += pr["proxy_requests"]
    tot["rounds"] += 1
    land = {k: v for k, v in ld.items() if k not in ("check", "round", "ok", "trigger_event", "activity_containers_at_end_of_hold", "ss_samples")}
    print(f"| {rid} | {ts} | {pre['watched_pods_docker']} pods, API ready {pre['api_ready']['total']}; {route} | {dm['watch_lines']}, {dm['max_gap_s']} s, first gone {dm['first_line_without_daemon_s_after_kill']} s | "
          f"{ct['samples_in_window']} x {ct['watched_containers']} = {ct['observations']}, {ct['violating_rows']} | {ev['watched_events']} of {ev['events_of_the_machine_in_window']} | "
          f"{pr['ticks']}, {pr['answered_200']} of {pr['probes']}, {pr['proxy_codes'] if pr['has_ingress_proxy'] else '-'} | {'yes' if ld['ok'] else 'NO'}: {json.dumps(land, sort_keys=True)} |")
print(f"\nrounds {tot['rounds']}, container observations {tot['observations']}, pod probes {tot['probes']}, proxy requests {tot['proxy']}")
