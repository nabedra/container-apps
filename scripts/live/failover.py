"""failover.py ACTION VICTIM [SECONDS] [PREFIX]: apply ACTION to the machine VICTIM while `nca --json
cluster status` is polled on every other controller (through its local socket), and report how the
cluster looked from outside. Every change of what a controller reports is printed with the time
since the action; the last line is one JSON object:

  {"no_leader_s": <seconds some observer saw no leader or no quorum>, "recovered_s": <seconds
   until every observer saw a leader with quorum again>, "leader": "<id>", "victim_back_s": ...}

ACTION: kill9    systemctl kill -s SIGKILL nca (systemd restarts the daemon after 2 s)
        stop     nca stop (the daemon stays down)
        dockerkill   docker kill the machine container
        none     observe only

The controllers are m1 m2 m4 (LIVE_CONTROLLERS); containers are named PREFIX-<machine> (default
nca-live). Only the standard library and the docker CLI are used.
"""

import json
import os
import subprocess
import sys
import threading
import time

action, victim = sys.argv[1], sys.argv[2]
secs = float(sys.argv[3]) if len(sys.argv) > 3 else 40
prefix = sys.argv[4] if len(sys.argv) > 4 else os.environ.get("LIVE_PREFIX", "nca-live")
ctrls = os.environ.get("LIVE_CONTROLLERS", "m1 m2 m4").split()
t_action = [None]
events = []  # (time, machine, leader or None, text)
lock = threading.Lock()
victim_back = [None]


def poll(m, watch_self):
    last = None
    end = time.time() + secs + 3
    while time.time() < end:
        try:
            p = subprocess.run(["docker", "exec", f"{prefix}-{m}", "timeout", "3", "nca", "--json", "cluster", "status"],
                               capture_output=True, text=True, timeout=8)
            if p.returncode == 0:
                d = json.loads(p.stdout)
                leader = d.get("leader_id") if d.get("quorum_available") else None
                cur = f"leader={d.get('leader_id')} quorum={d.get('quorum_available')}"
            else:
                leader = None
                cur = "ERR " + (p.stdout + p.stderr).strip().replace("\n", " ")[:80]
        except Exception as e:  # container stopped
            leader, cur = None, "ERR " + type(e).__name__
        if cur != last:
            with lock:
                events.append((time.time(), m, leader, cur, watch_self))
            last = cur
        time.sleep(0.2)


threads = [threading.Thread(target=poll, args=(m, m == victim)) for m in ctrls]
for t in threads:
    t.start()
time.sleep(3)
t0 = time.time()
cmd = {
    "kill9": ["docker", "exec", f"{prefix}-{victim}", "systemctl", "kill", "-s", "SIGKILL", "nca"],
    "stop": ["docker", "exec", f"{prefix}-{victim}", "nca", "stop"],
    "dockerkill": ["docker", "kill", f"{prefix}-{victim}"],
    "none": ["true"],
}[action]
subprocess.run(cmd, capture_output=True)
for t in threads:
    t.join()
events.sort()
lost = None
recovered = None
state = {}
final_leader = None
for ts, m, leader, text, is_victim in events:
    print(f"{ts - t0:+8.2f}s  {m}: {text}")
    if is_victim and action != "kill9":
        continue
    state[m] = leader  # what every observer reported before the action is the starting state
    if ts < t0:
        continue
    observers = [x for x in state if x != victim or action == "kill9"]
    if any(state[x] is None for x in observers) and lost is None:
        lost = ts - t0
    if lost is not None and recovered is None and all(state[x] for x in observers) and len(observers) >= 2:
        recovered = ts - t0
    if all(state.get(x) for x in observers):
        final_leader = next(iter(state[x] for x in observers))
print(json.dumps({"no_leader_s": None if lost is None else round(lost, 2),
                  "recovered_s": None if recovered is None else round(recovered, 2), "leader": final_leader}))
