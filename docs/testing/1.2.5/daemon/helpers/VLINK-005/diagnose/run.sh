#!/usr/bin/env bash
# VLINK-005, scenario (4) once more: brings up the cluster of the first check (../run.sh), runs check.py,
# puts what it kept next to each other (analyze.py), searches the kept files for secrets and removes
# everything with the prefix.
#
#   run.sh BINARY OUTDIR diagnose|rehearse
set -euo pipefail
binary=$(realpath "$1")
out=$(realpath -m "$2")
mode=${3:?diagnose or rehearse}
export FIX_PREFIX=${FIX_PREFIX:-nca-l5} FIX_SUBNET=${FIX_SUBNET:-172.31.185} FIX_OUT=${FIX_OUT:-172.31.195}
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
S=$HERE/../../shared
mkdir -p "$out"

date -u +%FT%TZ
uptime
python3 -I "$S/selftest.py" >"$out/selftest.log" 2>&1 || { grep BAD "$out/selftest.log"; exit 1; }
tail -1 "$out/selftest.log"
trap 'bash "$S/cluster.sh" down || true' EXIT
bash "$S/cluster.sh" machines 5 --binary "$binary"
bash "$S/cluster.sh" setup m1 --token a
bash "$S/cluster.sh" join m2 --role controller
bash "$S/cluster.sh" join m3 --role controller
bash "$S/cluster.sh" join m4 --role worker --label pool=app -- --ingress
bash "$S/cluster.sh" join m5 --role worker --label pool=app -- --ingress
eval "$(bash "$S/cluster.sh" env)"
uptime

rc=0
python3 "$HERE/check.py" --out "$out" --mode "$mode" || rc=$?
echo "check.py ended with $rc"
[ ! -f "$out/load.jsonl" ] || gzip -9 -f "$out/load.jsonl"
python3 "$HERE/analyze.py" "$out" "$FIX_WORK" || echo "analyze.py failed with $?"
bash "$S/observe.sh" "$FIX_WORK/out/obs" >/dev/null || echo "observe failed"
[ ! -f "$FIX_WORK/out/obs/events.json" ] || gzip -9 -c "$FIX_WORK/out/obs/events.json" >"$out/events.json.gz"

# Nothing kept may hold a code, a key, a token or the admin key; check that the search can find one.
# A file with a hit is removed before anything is uploaded.
python3 - "$S" "$out" <<'PY'
import json, os, sys
sys.path.insert(0, sys.argv[1])
from clients import scan
work = os.environ["FIX_WORK"]
webs = [os.path.join(work, "web", n) for n in sorted(os.listdir(os.path.join(work, "web")))]
extra = {"admin": open(os.path.join(work, "api_key")).read().strip()}
kept = scan([sys.argv[2]], webs, extra=extra)
control = scan([os.path.join(webs[0], "secrets")], webs)
for path in kept["hits"]:
    os.remove(path)
result = {"files": len(kept["files"]), "bytes": sum(kept["files"].values()), "hits": kept["hits"],
          "control_hits_in_secrets_folder": sum(sum(v.values()) for v in control["hits"].values())}
json.dump(result, open(os.path.join(sys.argv[2], "secret-scan.json"), "w"), indent=1)
print("secret scan:", json.dumps(result))
PY
ls -l "$out"
uptime
date -u +%FT%TZ
exit "$rc"
