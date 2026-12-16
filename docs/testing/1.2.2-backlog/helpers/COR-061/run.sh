#!/usr/bin/env bash
# COR-061 live run. Usage: run.sh OUT_DIR    (cluster must be up: live prepare && live enroll)
# Set LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE (defaults below); NCA_BIN names the binary of the cluster.
# Starts the two registries and the token server (up.py), runs check.py, removes the registries again, and
# searches the output directory for any of the random logins (a hit fails the run).
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor061} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t7}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
OUT=$(realpath -m "${1:?out dir}")
mkdir -p "$OUT"
WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
export PYTHONPATH=$HOME/nca123/$LIVE_CLONE/sdk/python/src
uptime >"$OUT/uptime.txt"
sha256sum "$WORK/nca" >"$OUT/binary.sha256" 2>&1
python3 "$HERE/up.py" up "$OUT" 2>&1 | tee "$OUT/up.log"
if [ "${PIPESTATUS[0]}" != 0 ]; then
    python3 "$HERE/up.py" down "$OUT"
    echo "registry setup failed"; exit 2
fi
python3 "$HERE/check.py" "$OUT" 2>&1 | tee "$OUT/run.log"
status=${PIPESTATUS[0]}
echo "run exit $status" >>"$OUT/uptime.txt"
uptime >>"$OUT/uptime.txt"
python3 "$HERE/up.py" down "$OUT" 2>&1 | tee -a "$OUT/up.log"
python3 - "$OUT" "$WORK/cor061/creds.json" <<'PY'
import json, os, sys
out, creds = sys.argv[1], json.load(open(sys.argv[2]))
values = [creds["basic"]["user"], creds["basic"]["password"], creds["token"]["user"], creds["token"]["password"],
          creds["wrong"]["basic"], creds["wrong"]["token"]]
hits = []
for root, _, files in os.walk(out):
    for name in files:
        data = open(os.path.join(root, name), "rb").read()
        hits += [name for v in values if v.encode() in data]
print("secret values found in the output directory:", len(hits), hits)
sys.exit(1 if hits else 0)
PY
leak=$?
[ "$status" = 0 ] && [ "$leak" != 0 ] && status=3
exit "$status"
