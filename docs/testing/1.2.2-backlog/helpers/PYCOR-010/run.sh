#!/usr/bin/env bash
# PYCOR-010: the scripted part and the live part on the SDK of this clone, then both on a copy whose deploy returns
# the revision read before the write.
# Usage: bash run.sh        (cluster up first: live prepare && live enroll, with LIVE_PREFIX, LIVE_SUBNET_PREFIX and LIVE_CLONE
#                            set; scripted part: python3 (3.14); live part: python3.11 on the host; about 5 minutes)
set -uo pipefail
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor010} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.247} LIVE_CLONE=${LIVE_CLONE:-t5}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
OUT=$HERE/../../evidence/assets/PYCOR-010
mkdir -p "$OUT/control"
PY=${PY:-python3.11}
{ echo "commit $(git -C "$REPO" rev-parse HEAD)"; date -u; uptime; "$PY" --version; python3 --version; openssl version; } >"$OUT/uptime.txt" 2>&1

echo "== product: scripted part"
python3 "$HERE/scripted.py" --out "$OUT" >"$OUT/scripted.stdout" 2>&1
echo "scripted exit $?" | tee -a "$OUT/uptime.txt"; tail -1 "$OUT/scripted.stdout"
uptime >>"$OUT/uptime.txt"
echo "== product: live part"
"$PY" "$HERE/live_check.py" --out "$OUT" >"$OUT/live.stdout" 2>&1
echo "live exit $?" | tee -a "$OUT/uptime.txt"; tail -1 "$OUT/live.stdout"
uptime >>"$OUT/uptime.txt"

# negative control: a cp -rL copy outside the clone, patched; the clone is never touched
WORK=$(mktemp -d /tmp/nca-bl-pycor010.XXXXXX)
cp -rL "$REPO/sdk/python/src" "$WORK/src"
find "$WORK" -name __pycache__ -prune -exec rm -rf {} +
python3 "$HERE/mutate.py" "$WORK/src/nabedra_container_apps"
diff -u "$REPO/sdk/python/src/nabedra_container_apps/cluster.py" "$WORK/src/nabedra_container_apps/cluster.py" >"$OUT/control/mutation.diff"
echo "== control: scripted part"
NCA_SDK_SRC="$WORK/src" python3 "$HERE/scripted.py" --out "$OUT/control" >"$OUT/control/scripted.stdout" 2>&1
echo "control scripted exit $?" | tee -a "$OUT/uptime.txt"; tail -1 "$OUT/control/scripted.stdout"
uptime >>"$OUT/uptime.txt"
echo "== control: live part"
"$PY" "$HERE/live_check.py" --sdk "$WORK/src" --out "$OUT/control" >"$OUT/control/live.stdout" 2>&1
echo "control live exit $?" | tee -a "$OUT/uptime.txt"; tail -1 "$OUT/control/live.stdout"
uptime >>"$OUT/uptime.txt"
rm -rf "$WORK"
( cd "$REPO" && echo "git diff of the product trees: $(git diff -- sdk daemon aws-handler | wc -l) lines" ) | tee -a "$OUT/uptime.txt"
