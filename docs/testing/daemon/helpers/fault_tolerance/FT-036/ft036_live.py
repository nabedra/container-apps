"""FT-036 live gap check (tester, 2026-12-07 final gap round): 5 machines (3 voters m1 m2 m3, 2 members m4 m5).
Phase 1: voters m2 and m3 stopped for 5 minutes (quorum lost); `nca status --json` on every running machine every 10 s.
Phase 2: voters back; member m5 cut off from every voter (iptables) for 5 minutes; same sampling on all 5 machines.
Every call is timed inside the machine (date +%s%N around the CLI) and must exit 0 within 2 s with role, last known leader
and view age; on the cut-off member the view age must grow by 10 s +- 2 s between consecutive calls.
`ft036_live.py control` instead runs the negative control (a build reading status through the leader, installed on m1 and
m4) for three rounds with m2 and m3 stopped.
Usage: LIVE_PREFIX=bbt-gap LIVE_SUBNET_PREFIX=172.31.248 python3 ft036_live.py OUT.jsonl [phase1|phase2|control] [rounds]"""
import json
import os
import re
import subprocess
import sys
import threading
import time

PREFIX = os.environ.get("LIVE_PREFIX", "bbt-gap")
SUB = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.248")
# SURVIVOR: the voter that stays up in phase 1 (default m1). The counterexample needs a survivor that is NOT the leader the
# cluster had before (the stopped voters include the leader), so the survivor must be chosen from `nca status` beforehand.
SURVIVOR = os.environ.get("SURVIVOR", "m1")
IP = {f"m{i}": f"{SUB}.{10 + i}" for i in range(1, 6)}
T0 = time.monotonic()
LOCK = threading.Lock()
OUT = open(sys.argv[1], "a")


def emit(**kw):
    kw["t"] = round(time.monotonic() - T0, 2)
    with LOCK:
        OUT.write(json.dumps(kw, default=str) + "\n")
        OUT.flush()


def dx(m, *cmd, timeout=60):
    return subprocess.run(["docker", "exec", "-i", f"{PREFIX}-{m}", *cmd], capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)


WRAP = 's=$(date +%s%N); out=$(nca status --json 2>&1); rc=$?; e=$(date +%s%N); echo "@@rc=$rc ms=$(( (e-s)/1000000 ))"; echo "$out"'


def sample(m, phase, rnd):
    t = time.time()
    try:
        p = dx(m, "sh", "-c", WRAP, timeout=30)
        text = p.stdout
    except subprocess.TimeoutExpired:
        emit(kind="sample", phase=phase, round=rnd, machine=m, wall=t, rc=None, ms=None, error="docker exec timeout 30 s")
        return
    mm = re.search(r"@@rc=(\d+) ms=(\d+)", text)
    rc, ms = (int(mm.group(1)), int(mm.group(2))) if mm else (None, None)
    body = text.split("\n", 1)[1] if "\n" in text else ""
    try:
        d = json.loads(body)
    except ValueError:
        d = {}
    loc = d.get("local") or {}
    emit(kind="sample", phase=phase, round=rnd, machine=m, wall=t, rc=rc, ms=ms, role=loc.get("role"),
         leader=loc.get("leader"), leader_addr=loc.get("leader_addr"), view_age_ms=loc.get("view_age_ms"),
         cluster_ok=d.get("cluster") is not None, error=(d.get("error") or {}).get("message") if d else body[:120])


def run_rounds(phase, machines, rounds):
    for r in range(rounds):
        start = time.monotonic()
        ths = [threading.Thread(target=sample, args=(m, phase, r)) for m in machines]
        for th in ths:
            th.start()
        for th in ths:
            th.join()
        left = 10 - (time.monotonic() - start)
        if left > 0 and r < rounds - 1:
            time.sleep(left)


def wait_healthy(secs=180):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        p = dx("m1", "nca", "--json", "cluster", "status")
        try:
            d = json.loads(p.stdout)
            if p.returncode == 0 and len(d.get("voters", [])) == 3:
                st = dx("m1", "nca", "--json", "machines", "list").stdout
                if st and all(i.get("status") == "ready" for i in json.loads(st)["items"]):
                    return True
        except ValueError:
            pass
        time.sleep(4)
    return False


def main():
    mode = sys.argv[2] if len(sys.argv) > 2 else "phase1"
    rounds = int(sys.argv[3]) if len(sys.argv) > 3 else 30
    if mode == "phase1":
        stopped = [m for m in ("m1", "m2", "m3") if m != SURVIVOR]
        emit(kind="event", what=f"stop voters {' '.join(stopped)} (survivor {SURVIVOR})")
        for m in stopped:
            dx(m, "systemctl", "stop", "nca")
        time.sleep(12)
        emit(kind="event", what="phase 1 sampling starts", running=[SURVIVOR, "m4", "m5"])
        run_rounds("phase1", [SURVIVOR, "m4", "m5"], rounds)
        for m in stopped:
            dx(m, "systemctl", "start", "nca")
        emit(kind="event", what="voters restarted", healthy=wait_healthy())
    elif mode == "phase2":
        voters = [IP["m1"], IP["m2"], IP["m3"]]
        for ip in voters:
            dx("m5", "iptables", "-I", "OUTPUT", "-d", ip, "-j", "DROP")
            dx("m5", "iptables", "-I", "INPUT", "-s", ip, "-j", "DROP")
        emit(kind="event", what="m5 cut off from every voter")
        time.sleep(12)
        emit(kind="event", what="phase 2 sampling starts", running=["m1", "m2", "m3", "m4", "m5"])
        run_rounds("phase2", ["m1", "m2", "m3", "m4", "m5"], rounds)
        for ip in voters:
            dx("m5", "iptables", "-D", "OUTPUT", "-d", ip, "-j", "DROP")
            dx("m5", "iptables", "-D", "INPUT", "-s", ip, "-j", "DROP")
        emit(kind="event", what="m5 reconnected")
    else:  # control: neg build already installed on m1 and m4
        for m in ("m2", "m3"):
            dx(m, "systemctl", "stop", "nca")
        time.sleep(12)
        emit(kind="event", what="control sampling starts (neg build on m1, m4)")
        run_rounds("control", ["m1", "m4"], rounds)
        for m in ("m2", "m3"):
            dx(m, "systemctl", "start", "nca")


main()
