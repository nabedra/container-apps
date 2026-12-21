#!/usr/bin/env python3
"""Diagnosis of the pods' exit time (not a counted part): the check's pod command, started and stopped by plain docker in the
idle host m5, no NCA daemon enrolled. Per container: kill event, die event, and the container's own FinishedAt (the
process exit time as containerd reports it). Rounds: A idle host, B with two busy loops in the machine container
(the 2 CPUs of the machine saturated)."""
import json, subprocess, sys, time, datetime, threading
PFX = "nca-bl-cor018"
M5 = f"{PFX}-m5"
IMAGE = "172.31.242.29:5000/live/busybox:stable"
CMD = "trap 'exit 0' TERM; sleep 3600 & wait"
N = int(sys.argv[2]) if len(sys.argv) > 2 else 8
ROUNDS = int(sys.argv[3]) if len(sys.argv) > 3 else 6
out = open(sys.argv[1], "w")
def dx(*a, inp=None, timeout=120):
    return subprocess.run(["docker", "exec", "-i", M5, *a], capture_output=True, text=True, input=inp, timeout=timeout)
def ns(t):  # RFC3339 nano -> seconds
    t = t.rstrip("Z"); head, _, frac = t.partition(".")
    base = datetime.datetime.strptime(head, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc).timestamp()
    return base + float("0." + frac) if frac else base
def say(rec):
    out.write(json.dumps(rec, sort_keys=True) + "\n"); out.flush(); print(json.dumps(rec, sort_keys=True), flush=True)
r = dx("docker", "pull", IMAGE); say({"pull_rc": r.returncode, "err": r.stderr[-200:]})
def one_round(label, hog):
    names = [f"d{label}{i}" for i in range(N)]
    dx("sh", "-c", "docker rm -f " + " ".join(names) + " >/dev/null 2>&1; true")
    for n in names:
        r = dx("docker", "run", "-d", "--name", n, IMAGE, "sh", "-c", CMD)
        if r.returncode: say({"run_failed": r.stderr[-200:]}); return
    time.sleep(3)
    hogs = []
    if hog:
        hogs = [subprocess.Popen(["docker", "exec", M5, "sh", "-c", "while :; do :; done"]) for _ in range(2)]
        time.sleep(1)
    la = open("/proc/loadavg").read().split()[0]
    ev = subprocess.Popen(["docker", "exec", "-i", M5, "timeout", "60", "docker", "events", "--format", "{{json .}}", "--filter", "type=container"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    lines = []
    threading.Thread(target=lambda: [lines.append(l) for l in ev.stdout], daemon=True).start()
    time.sleep(1)
    t0 = time.time()
    procs = [subprocess.Popen(["docker", "exec", M5, "docker", "stop", "-t", "20", n], stdout=subprocess.DEVNULL) for n in names]
    for p in procs: p.wait()
    t_stop_all = time.time() - t0
    time.sleep(1)
    ev.kill()
    for h in hogs: h.kill()
    if hog: dx("sh", "-c", "pkill -f 'while :; do :; done'; true")
    kills, dies = {}, {}
    for l in lines:
        try: d = json.loads(l)
        except ValueError: continue
        a = d.get("Actor", {}).get("Attributes", {}); nm = a.get("name")
        if nm not in names: continue
        if d["Action"] == "kill" and a.get("signal") == "15": kills[nm] = d["timeNano"] / 1e9
        if d["Action"] == "die": dies[nm] = d["timeNano"] / 1e9
    for n in names:
        r = dx("docker", "inspect", "-f", "{{.State.FinishedAt}} {{.State.ExitCode}}", n)
        fin, _, code = r.stdout.strip().partition(" ")
        fin_s = ns(fin) if fin else None
        k, di = kills.get(n), dies.get(n)
        say({"round": label, "hog": hog, "load_host": la, "c": n, "kill_to_die_s": None if k is None or di is None else round(di - k, 3),
             "kill_to_finished_s": None if k is None or fin_s is None else round(fin_s - k, 3),
             "finished_to_die_s": None if di is None or fin_s is None else round(di - fin_s, 3), "exit": code, "stop_cmd_all_s": round(t_stop_all, 2)})
    dx("sh", "-c", "docker rm -f " + " ".join(names) + " >/dev/null 2>&1; true")
say({"start": time.strftime("%H:%M:%S"), "uptime": open("/proc/loadavg").read().strip(), "n": N, "image": IMAGE, "cmd": CMD})
for k in range(ROUNDS): one_round(f"a{k}", False)
for k in range(ROUNDS): one_round(f"b{k}", True)
say({"end": time.strftime("%H:%M:%S"), "uptime": open("/proc/loadavg").read().strip()})
