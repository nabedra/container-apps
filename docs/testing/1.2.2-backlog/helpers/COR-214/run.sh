#!/usr/bin/env bash
# COR-214 live run. Usage: run.sh OUT_DIR SEED
# The fleet must be up and idle (shared/fleet.sh up LOG, FLEET_SIZE=4, with NCA_BIN the daemon under test). Set LIVE_PREFIX,
# LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below). Starts the four stand-in registries (up.py), runs check.py (which makes the
# cluster: m1, m2 and m4 are controllers, m3 joins as a worker in the middle of the run), removes the registries again, and searches the
# output directory for every random password (a hit fails the run).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor214} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.246} LIVE_CLONE=${LIVE_CLONE:-t12}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
SEED=${2:?seed}
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
python3 "$HERE/up.py" up "$OUT" "$SEED" 2>&1 | tee "$OUT/up.log"
if [ "${PIPESTATUS[0]}" != 0 ]; then
    python3 "$HERE/up.py" down "$OUT"
    echo "registry setup failed"; exit 2
fi
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/run.log"
status=${PIPESTATUS[0]}
echo "run exit $status" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
for k in a b ghcr dhub; do
    case $k in a|b) n=reg-$k ;; *) n=$k ;; esac
    docker logs "$LIVE_PREFIX-$n" >"$OUT/registry-$k.log" 2>&1
done
python3 "$HERE/up.py" down "$OUT" 2>&1 | tee -a "$OUT/up.log"
python3 - "$OUT" "$WORK/cor214/creds.json" <<'PY'
import json, os, sys
out, creds = sys.argv[1], json.load(open(sys.argv[2]))
# the registries' logs name the random user names: written as labels in the files that are kept
labels = {creds["a"]["user"]: "<user-a>", creds["a"]["user2"]: "<user-a2>", creds["b"]["user"]: "<user-b>",
          creds["ghcr"]["user"]: "<user-ghcr>", creds["dhub"]["user"]: "<user-dhub>"}
for name in os.listdir(out):
    if name.startswith("registry-") and name.endswith(".log"):
        path = os.path.join(out, name)
        text = open(path).read()
        for user, label in labels.items():
            text = text.replace(user, label)
        open(path, "w").write(text)
values = [creds["a"]["pw1"], creds["a"]["pw2"], creds["a"]["pw_user2"], creds["b"]["pw"], creds["ghcr"]["pw"], creds["dhub"]["pw"], creds["wrong"]]
users = [creds["a"]["user"], creds["a"]["user2"], creds["b"]["user"], creds["ghcr"]["user"], creds["dhub"]["user"]]
hits = []
for root, _, files in os.walk(out):
    for name in files:
        data = open(os.path.join(root, name), "rb").read()
        hits += [(name, "password") for v in values if v.encode() in data]
        hits += [(name, "user") for v in users if v.encode() in data]
print("random passwords or user names found in the output directory:", len(hits), sorted(set(hits)))
sys.exit(1 if any(k == "password" for _, k in hits) else 0)
PY
leak=$?
[ "$status" = 0 ] && [ "$leak" != 0 ] && status=3
exit "$status"
