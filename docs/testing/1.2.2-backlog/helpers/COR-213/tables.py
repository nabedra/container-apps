#!/usr/bin/env python3
"""The tables of the note from a run's results.json. Usage: tables.py OUT_DIR"""
import json
import os
import sys

R = json.load(open(os.path.join(sys.argv[1], "results.json")))


def rng(values, digits=3):
    values = [v for v in values if v is not None]
    if not values:
        return "-"
    lo, hi = min(values), max(values)
    return f"{lo:.{digits}f}" if lo == hi else f"{lo:.{digits}f} to {hi:.{digits}f}"


print("meta", json.dumps(R["meta"]))
print("\n## Ten runs, one line per run\n")
print("| run | load (command, end) | stopped | requests before / after SIGTERM (per pod) | last request to SIGTERM, s | "
      "command to SIGTERM, s | command to die, s | leaving traffic to die, s | SIGTERM to SIGKILL, s | leaving traffic to gone, s | "
      "requests: sent, failed, answered by survivors | exit |")
print("|---|---|---|---|---|---|---|---|---|---|---|---|")
for name, r in R["runs"].items():
    p = r["pods"]
    gone = "drain_to_gone_machines" if name.startswith("remove") else "drain_to_gone_app"
    print(f"| {name} | {r['load_at_command']:.2f}, {r['load_at_end']:.2f} | {r['stopped']} | "
          f"{', '.join(str(x['requests_before']) + '/' + str(x['requests_after']) for x in p)} | "
          f"{rng([x['last_request_to_sigterm'] for x in p])} | {rng([x['cmd_to_kill15'] for x in p])} | "
          f"{rng([x['cmd_to_die'] for x in p])} | {rng([x['drain_to_die'] for x in p])} | "
          f"{rng([x['kill15_to_kill9'] for x in p])} | {rng([x[gone] for x in p])} | "
          f"{r['requests']['sent']} at {r['requests']['rate']}/s, {r['failed']}, {r['answered_by_survivors']} | "
          f"{','.join(sorted({str(x['exit']) for x in p}))} |")
print("\n## Every stopped pod\n")
print("| run | slot, machine | SIGTERM log after kill 15 | SIGTERM to process's EXIT line | SIGTERM to die | kill 9 to die | "
      "SIGTERM log to last heartbeat | in flight at SIGTERM | accepted unanswered | connections after SIGTERM | "
      "first read draining or stopped before SIGTERM by | DNS at SIGTERM lists itself | states read |")
print("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
for name, r in R["runs"].items():
    for x in r["pods"]:
        dns = [d for d in x["dns"] if d["why"] == "sigterm"]
        k9 = None if x["t_kill9"] is None or x["t_die"] is None else x["t_die"] - x["t_kill9"]
        states = x["states_machines"] if name.startswith("remove") else x["states_app"]
        print(f"| {name} | {x['slot']}, {x['machine']} | {rng([x['kill15_to_sigterm_log']])} | "
              f"{rng([x['sigterm_log_to_exit_line']])} | {rng([x['sigterm_log_to_die']])} | {rng([k9])} | "
              f"{rng([x['sigterm_log_to_last_hb']])} | {x['in_flight_at_sigterm']} | {x['accepted_unanswered']} | "
              f"{x['connections_after_sigterm']} | {rng([x['read_draining_before_sigterm_log']])} | "
              f"{', '.join(str(d['own_listed']) for d in dns) or '-'} | {' '.join(states)} |")
print("\n## Statuses of each run's requests\n")
for name, r in R["runs"].items():
    print(name, json.dumps(r["statuses"]), "failed before the command:", r["failed_before_command"],
          "command returned after", r["command_returned_after"], "s; api reads", json.dumps(r["api_reads"]),
          "errors", len(r["api_errors"]))
print("\n## Requests a pod read whose answer never reached the client, per stop cause\n")
print("| stop cause | runs | requests read by pods | never answered to the client | answered by another pod |")
print("|---|---|---|---|---|")
causes = {}
for name, r in R["runs"].items():
    causes.setdefault(name.split(":")[0], []).append(r["reads"])
if R["point11"]:
    causes["(11) scale-down"] = [x["reads"] for x in R["point11"].values()]
for cause, rows in causes.items():
    print(f"| {cause} | {len(rows)} | " + " | ".join(str(sum(x[k] for x in rows)) for k in ("read", "lost", "other_pod")) + " |")
print("\n## Point (11)\n")
for name, x in R["point11"].items():
    print(name, json.dumps({k: x.get(k) for k in (
        "load_at_command", "load_at_end", "machine", "cmd_to_drain", "cmd_to_kill15", "cmd_to_die", "cmd_to_destroy",
        "kill15_to_kill9", "exit", "sigterm_log_to_die", "sigterm_log_to_exit_line", "read_draining_before_sigterm_log",
        "requests_before", "requests_after", "answered_by_pod", "sent_after_line_answered_by_pod", "arrived_after_line",
        "failed", "file", "same_machine", "states_app", "accepted_unanswered")}))
