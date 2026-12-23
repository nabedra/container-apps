#!/usr/bin/env bash
# VLINK-003 on the commit that ships: ../run.sh, one directory deeper (see EXPECTED.md).
#
#   run.sh full    BINARY     the check of (1) to (4)
#   run.sh control BINARY     (3) on the control build (../control.patch on the same commit)
#
# Run from a script file with `bash -l`. FIX_PREFIX, FIX_SUBNET and FIX_OUT may be set; the defaults
# are this record's. Results stay in $FIX_WORK/out/res; no key, code or token is written there.
set -uo pipefail
mode=${1:?full or control}
binary=${2:?the nca binary under test}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
S=$(cd "$HERE/../../shared" && pwd)
export FIX_PREFIX=${FIX_PREFIX:-nca-l3} FIX_SUBNET=${FIX_SUBNET:-172.31.183} FIX_OUT=${FIX_OUT:-172.31.193}
export PYTHONDONTWRITEBYTECODE=1
suffix=""
[ "$mode" = full ] || suffix=-$mode
export FIX_WORK=${FIX_WORK:-$HOME/nca127/live-$FIX_PREFIX$suffix}
quiet=$HOME/nca127/bin/quiet

echo "== $mode starts $(date -u +%FT%TZ); $(uptime)"
[ ! -x "$quiet" ] || "$quiet" wait
sha256sum "$binary"
"$binary" version
echo "website self-test: $(python3 -I "$S/selftest.py" | tail -1)"

trap 'bash "$S/cluster.sh" down' EXIT
mkdir -p "$FIX_WORK"
bash "$S/cluster.sh" up --binary "$binary" --controllers 3 --workers 1 --token admin --ingress m2 2>&1 |
    tee "$FIX_WORK/up.log"
[ "${PIPESTATUS[0]}" = 0 ] || { echo "the cluster did not come up"; exit 1; }
eval "$(bash "$S/cluster.sh" env)"
export OUT=$FIX_WORK/out/res
mkdir -p "$OUT"
cp "$FIX_WORK/up.log" "$OUT/up.log"
cp "$FIX_WORK/candidate.sha256" "$OUT/candidate.sha256"

python3 -u "$HERE/wrapper.py" "$mode"
echo "check.py exit $?"

# The CPU limit and the throttling of every pod that is still there.
for n in 1 2 3 4; do
    docker exec "$FIX_PREFIX-m$n" sh -c 'for id in $(docker ps -q --no-trunc --filter label=nca.alloc); do
        echo "$(docker inspect -f "{{index .Config.Labels \"nca.alloc\"}} nanocpus={{.HostConfig.NanoCpus}}" "$id")" \
            "cpu.max=$(timeout 20 docker exec "$id" cat /sys/fs/cgroup/cpu.max 2>/dev/null | tr " " "/")" \
            "$(timeout 20 docker exec "$id" cat /sys/fs/cgroup/cpu.stat 2>/dev/null | grep -E "^(nr_periods|nr_throttled|throttled_usec)" | tr "\n" " ")"
        done' </dev/null 2>/dev/null | sed "s/^/m$n /"
done >"$OUT/pod-cpu.txt"

bash "$S/observe.sh" "$FIX_WORK/out/after" >/dev/null 2>&1
gzip -c "$FIX_WORK/web/web/calls.jsonl" >"$OUT/calls.jsonl.gz"

# No key, code or token in anything that is kept, and the search finds what is there.
python3 - "$OUT" "$FIX_WORK" <<'PY' | tee "$OUT/scan.txt"
import json, os, sys
sys.path.insert(0, os.environ["FIX_HELPERS"])
from clients import scan
out, work = sys.argv[1], sys.argv[2]
extra = {"admin key": open(work + "/api_key").read().strip()}
keys = work + "/keys"
for name in sorted(os.listdir(keys)) if os.path.isdir(keys) else []:
    extra["API key " + name] = open(os.path.join(keys, name)).read().strip()
web = work + "/web/web"
found = scan([out, work + "/out/after"], [web], extra=extra)
print("search:", len(found["files"]), "files,", sum(found["files"].values()), "bytes,", len(found["secrets"]),
      "secrets, hits:", json.dumps(found["hits"]))
control = scan([web + "/secrets"], [web])
print("control, the website's secrets folder:", len(control["hits"]), "of", len(control["secrets"]), "found")
PY
rm -rf "$FIX_WORK/keys" "$FIX_WORK/certs"
bash "$S/cluster.sh" down
trap - EXIT
echo "== $mode ends $(date -u +%FT%TZ); $(uptime)"
