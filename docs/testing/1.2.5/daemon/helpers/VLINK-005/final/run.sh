#!/usr/bin/env bash
# VLINK-005 on the commit that ships: ../run.sh with the firmware hidden in the machines, the check.py
# beside this file (it runs ../check.py with the diagnosis run's client and recorders), summary.py, and a
# secret search that removes a file with a hit. EXPECTED.md says every difference.
#
#   run.sh BINARY OUTDIR [SCENARIOS]
set -euo pipefail
binary=$(realpath "$1")
out=$(realpath -m "$2")
only=${3:-1,2,3,4,5}
export FIX_PREFIX=${FIX_PREFIX:-nca-l5} FIX_SUBNET=${FIX_SUBNET:-172.31.185} FIX_OUT=${FIX_OUT:-172.31.195}
export FIX_WORK=$HOME/nca127/live-$FIX_PREFIX PYTHONDONTWRITEBYTECODE=1
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
S=$HERE/../../shared
mkdir -p "$out"

date -u +%FT%TZ
uptime
~/nca127/bin/quiet wait
python3 -I "$S/selftest.py" >"$out/selftest.log" 2>&1 || { grep BAD "$out/selftest.log"; exit 1; }
tail -1 "$out/selftest.log"
trap 'bash "$S/cluster.sh" down || true' EXIT
bash "$S/cluster.sh" machines 5 --binary "$binary"
# The machines are on no cloud: hide the firmware of the runner's virtual machine, at every boot.
for m in m1 m2 m3 m4 m5; do
    docker exec -i "$FIX_PREFIX-$m" sh -ec 'cat >/etc/systemd/system/fix-nocloud.service' <<'UNIT'
[Unit]
Description=fixture: this machine is on no cloud, the firmware of the runner is hidden
Before=nca.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/mount -t tmpfs -o ro,size=4k tmpfs /sys/class/dmi/id
[Install]
WantedBy=multi-user.target
UNIT
    docker exec "$FIX_PREFIX-$m" sh -ec 'systemctl daemon-reload; systemctl enable --quiet --now fix-nocloud.service
        echo "entries of /sys/class/dmi/id: $(ls -A /sys/class/dmi/id | wc -l); /sys/hypervisor/uuid: $([ -e /sys/hypervisor/uuid ] && echo present || echo absent)"' |
        sed "s/^/$m: /"
done
bash "$S/cluster.sh" setup m1 --token a
bash "$S/cluster.sh" join m2 --role controller
bash "$S/cluster.sh" join m3 --role controller
bash "$S/cluster.sh" join m4 --role worker --label pool=app -- --ingress
bash "$S/cluster.sh" join m5 --role worker --label pool=app -- --ingress
eval "$(bash "$S/cluster.sh" env)"
uptime
rc=0
python3 "$HERE/check.py" --out "$out" --only "$only" || rc=$?
echo "check.py ended with $rc"
[ ! -f "$out/load.jsonl" ] || gzip -9 -f "$out/load.jsonl"
python3 "$HERE/summary.py" "$out" "$FIX_PREFIX" || echo "summary.py failed with $?"

bash "$S/observe.sh" "$FIX_WORK/out/obs" >/dev/null || echo "observe failed"
for m in m1 m2 m3 m4 m5; do
    f=$FIX_WORK/out/obs/$m.nca.log
    [ ! -f "$f" ] || grep -aiE 'link|leader|election|vote|term|Started|Stopp|audit' "$f" | gzip -9 >"$out/$m.nca-filtered.log.gz" || true
done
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
for path in {p for found in kept["hits"].values() for p in found}:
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
