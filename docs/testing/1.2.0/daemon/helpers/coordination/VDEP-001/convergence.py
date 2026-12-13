#!/usr/bin/env python3
"""Time the convergence of a failover from a sampler trace.

  convergence.py SAMPLER_TRACE T_KILL_MS T_RESTART_MS OLD_LEADER_ID

SAMPLER_TRACE lines: "<epoch ms> <machine> <compact cluster status JSON | unreachable>", one
controller per line, swept m1, m2, m4 about every 0.5 s. T_RESTART_MS is the moment the restarted
controller was started (or first answered again). Converged means the latest answers of all three
controllers carry the same cluster ID, voters, leader, quorum flag and machine count. Prints one
JSON object; exits 1 when that took longer than 60 s or never happened.
"""
import json
import sys

trace, t_kill, t_restart, old = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]
rows = []
for line in open(trace):
    parts = line.split(" ", 2)
    if len(parts) < 3:
        continue
    try:
        status = json.loads(parts[2])
    except ValueError:
        status = None
    rows.append((int(parts[0]), parts[1], status))

new_leader_at = next((t for t, _, s in rows
                      if t >= t_kill and s and s.get("leader_id") and s["leader_id"] != old
                      and s.get("quorum_available")), None)

latest, converged = {}, None
for t, machine, s in rows:
    latest[machine] = s
    if t < t_restart or len(latest) < 3 or any(v is None for v in latest.values()):
        continue
    views = {(v["id"], tuple(v["voter_ids"]), v["leader_id"], v["quorum_available"], v["machine_count"])
             for v in latest.values()}
    if len(views) == 1:
        converged = t
        break

result = {
    "killed_leader": old,
    "new_leader_visible_ms_after_kill": None if new_leader_at is None else new_leader_at - t_kill,
    "all_controllers_agree_ms_after_restart": None if converged is None else converged - t_restart,
    "limit_ms": 60000,
}
result["within_limit"] = converged is not None and converged - t_restart <= 60000
print(json.dumps(result, sort_keys=True))
sys.exit(0 if result["within_limit"] else 1)
