#!/usr/bin/env python3
"""Tables from the raw.json of one COR-069 run: one line per stray (timing and signals), then what the cluster showed
while the stray lived (pods, DNS, ingress). Usage: summarize.py RAW_JSON"""
import json
import sys

d = json.load(open(sys.argv[1]))
base_dns = d.get("dns_base", {}).get("addresses")
print("case\trep\tmode\tstray\tdiscarded\telapsed_s\twithin_bound\tsigterm_after_start_s\tsigkill_after_sigterm_s\tdie_exit\tload1_before\tload1_after")
for r in d["reps"]:
    t0 = r["started_epoch"]
    ev = {}
    for e in r["events"]:
        key = e["action"] + (e["signal"] if e["action"] == "kill" else "")
        ev.setdefault(key, round(e["epoch"] - t0, 2))
    die = next((e["exit_code"] for e in r["events"] if e["action"] == "die"), "")
    term, kill = ev.get("kill15"), ev.get("kill9")
    gap = round(kill - term, 2) if term is not None and kill is not None else ""
    print("\t".join(str(x) for x in (r["case"], r["rep"], r["mode"], r["stray"], len(r.get("discarded_attempts", [])), r["elapsed_s"], r["within_bound"],
                                      term, gap, die, r["load_before"][0], r["load_after"][0])))
print()
print("steps of each stray's removal, seconds after its State.StartedAt ('-': not seen; a stray that handles SIGTERM gets no SIGKILL)")
steps = ["daemon_stop_request_s", "sigterm_event_s", "dockerd_using_the_force_s", "sigkill_event_s", "task_exit_s", "die_event_s",
         "daemon_remove_request_s", "destroy_event_s", "gone_from_docker_ps_s"]
print("\t".join(["case", "rep", "mode"] + steps + ["stop_to_sigkill_s", "sigkill_to_gone_s"]))
for r in d["reps"]:
    t = r.get("times", {})
    stop, force, gone = t.get("daemon_stop_request_s"), t.get("dockerd_using_the_force_s"), t.get("gone_from_docker_ps_s")
    row = [r["case"], r["rep"], r["mode"]] + [t.get(k) for k in steps]
    row += [None if None in (stop, force) else round(force - stop, 3), None if None in (force, gone) else round(gone - force, 3)]
    print("\t".join("-" if x is None else str(x) for x in row))
print()
print("samples taken while a stray lived: case rep age_s | pods equal to the first sample of the run | svc.internal equals base | ingress m1 / m2 status | stray state")
first = next((s["pods"] for r in d["reps"] for s in r["samples"]), None)
for r in d["reps"]:
    for s in r["samples"]:
        print(r["case"], r["rep"], s["age_s"], "|", "pods_equal" if s["pods"] == first else "pods_DIFFER:%d" % len(s["pods"]), "|",
              s["dns_svc"]["addresses"] == base_dns, "|", s["route"]["m1"]["status"], s["route"]["m2"]["status"], "|", s["stray"]["status"] if s["stray"] else None)
print()
print("probes:", json.dumps(d.get("probes"), sort_keys=True))
print("pods_before_equal_after:", [(r["case"], r["rep"], r["pods_before_equal_after"]) for r in d["reps"] if not r["pods_before_equal_after"]] or "all reps")
print("containers_changed/added over all reps:", sum(len(r["containers_changed"]) for r in d["reps"]), sum(len(r["containers_added"]) for r in d["reps"]))
