#!/usr/bin/env bash
# EDGE-014 diagnosis of the control: why the container of an accepted 131,073-byte entry fails. Needs mut-EDGE-014.
# One app, scale 1, no check. Prints what Docker of the machine reports for its container. Removes the cluster afterwards.
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-edge014} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.236} LIVE_CLONE=${LIVE_CLONE:-t2}
SELF=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=${1:?usage: diagnose-control.sh OUT_FILE}
export NCA_BIN=$HOME/nca123/rel/mut-EDGE-014 LIVE_WORK=$HOME/nca123/live-$LIVE_PREFIX
cd "$SELF/../../../../.."
"$HOME/nca123/bin/live" clean >/dev/null 2>&1; rm -rf "$LIVE_WORK"
nice -n 19 "$HOME/nca123/bin/live" prepare >/dev/null 2>&1 && nice -n 19 "$HOME/nca123/bin/live" enroll >/dev/null 2>&1 || { echo "cluster failed"; exit 2; }
cd "$SELF"
{
    uptime
    python3 - <<'EOF'
import sys, json, time, subprocess
sys.argv = ["check.py", "/tmp/e14diag"]
import importlib.util
spec = importlib.util.spec_from_file_location("chk", "check.py")
chk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(chk)
L = chk.L
big = chk.entry_value(chk.NAME, chk.ENTRY_MAX) + "x"
res = chk.deploy_raw("m1", [chk.mkenv("e14-envdiag", 1, big)])
print("deploy status", res["status"], "entry bytes", len(chk.NAME) + 1 + len(big.encode()) + 1)
time.sleep(25)
pods = json.loads(L.raw("m1", "GET", "/v3/apps/e14-envdiag/pods")["text"])["items"]
print("pods", [(p["id"], p["state"], p.get("message")) for p in pods])
for m in ("m1", "m2", "m3", "m4"):
    for cid, name, status in L.containers_of(m, "e14-envdiag"):
        print("container", m, name, status)
        fmt = "{{.State.Status}} exit={{.State.ExitCode}} error={{.State.Error}} oom={{.State.OOMKilled}} restarts={{.RestartCount}}"
        r = subprocess.run(["docker", "exec", L.live.container(m), "docker", "inspect", "--format", fmt, cid], capture_output=True, text=True)
        print("inspect", r.stdout.strip()[:400], r.stderr.strip()[:200])
        r = subprocess.run(["docker", "exec", L.live.container(m), "docker", "logs", "--tail", "5", cid], capture_output=True, text=True)
        print("logs", (r.stdout + r.stderr).strip()[:600])
r = subprocess.run(["docker", "exec", L.live.container("m1"), "journalctl", "-u", "docker", "--no-pager", "-n", "400"], capture_output=True, text=True)
lines = [l for l in r.stdout.splitlines() if "e14-envdiag" in l or "argument list" in l.lower() or "E2BIG" in l]
print("docker journal lines about it:", len(lines))
for l in lines[-4:]:
    print("journal", l[-420:])
EOF
    uptime
} >"$OUT" 2>&1
"$HOME/nca123/bin/live" clean >/dev/null 2>&1; rm -rf "$LIVE_WORK"
cat "$OUT" | cut -c1-500
