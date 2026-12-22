#!/usr/bin/env bash
# VLINK-005: brings the cluster of EXPECTED.md up, runs check.py, snapshots, searches the kept files for
# secrets and removes everything with the prefix.
#
#   run.sh BINARY OUTDIR [SCENARIOS]      e.g. run.sh ~/nca127/rel/nca-125-5b6b96b6 ~/nca127/t-l5/.run/full
#
# FIX_PREFIX, FIX_SUBNET and FIX_OUT default to nca-l5, 172.31.185 and 172.31.195.
set -euo pipefail
binary=$(realpath "$1")
out=$(realpath -m "$2")
only=${3:-1,2,3,4,5}
export FIX_PREFIX=${FIX_PREFIX:-nca-l5} FIX_SUBNET=${FIX_SUBNET:-172.31.185} FIX_OUT=${FIX_OUT:-172.31.195}
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
S=$HERE/../shared
mkdir -p "$out"

date -u +%FT%TZ
uptime
~/nca127/bin/quiet wait
python3 -I "$S/selftest.py" >"$out/selftest.log" 2>&1 || { grep BAD "$out/selftest.log"; exit 1; }
tail -1 "$out/selftest.log"
trap 'bash "$S/cluster.sh" down || true' EXIT
# REUSE=1: the cluster is already up (by an earlier run of this script that injected no fault).
if [ -z "${REUSE:-}" ]; then
    bash "$S/cluster.sh" machines 5 --binary "$binary"
    bash "$S/cluster.sh" setup m1 --token a
    bash "$S/cluster.sh" join m2 --role controller
    bash "$S/cluster.sh" join m3 --role controller
    bash "$S/cluster.sh" join m4 --role worker --label pool=app -- --ingress
    bash "$S/cluster.sh" join m5 --role worker --label pool=app -- --ingress
else
    cmp "$binary" "$FIX_WORK/nca"
fi
eval "$(bash "$S/cluster.sh" env)"
rc=0
python3 "$HERE/check.py" --out "$out" --only "$only" || rc=$?
echo "check.py ended with $rc"

bash "$S/observe.sh" "$FIX_WORK/out/obs" >/dev/null || echo "observe failed"
for m in m1 m2 m3 m4 m5; do
    f=$FIX_WORK/out/obs/$m.nca.log
    [ ! -f "$f" ] || grep -aiE 'link|leader|election|vote|term|Started|Stopp|audit' "$f" | gzip -9 >"$out/$m.nca-filtered.log.gz" || true
done
# Nothing kept may hold a code, a key, a token or the admin key; check that the search can find one.
python3 - "$S" "$out" <<'PY'
import json, os, sys
sys.path.insert(0, sys.argv[1])
from clients import scan
work = os.environ["FIX_WORK"]
webs = [os.path.join(work, "web", n) for n in sorted(os.listdir(os.path.join(work, "web")))]
extra = {"admin": open(os.path.join(work, "api_key")).read().strip()}
kept = scan([sys.argv[2]], webs, extra=extra)
control = scan([os.path.join(webs[0], "secrets")], webs)
result = {"files": len(kept["files"]), "bytes": sum(kept["files"].values()), "hits": kept["hits"],
          "control_hits_in_secrets_folder": sum(sum(v.values()) for v in control["hits"].values())}
json.dump(result, open(os.path.join(sys.argv[2], "secret-scan.json"), "w"), indent=1)
print("secret scan:", json.dumps(result))
PY
uptime
date -u +%FT%TZ
exit "$rc"
