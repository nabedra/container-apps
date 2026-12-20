#!/usr/bin/env bash
# PYFT-009, scripted part: the check on the SDK of this clone, then the same check on two patched copies (M1, M2).
# Usage: bash run_scripted.sh        (WSL, python3 = 3.14; about 7 minutes for the real SDK, up to 12 for the control)
# S7 (the 5 minute window) runs in a second process at the same time as the rest, because it only waits.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-009/scripted"
MUT="$HOME/nca123/rel/mut-PYFT-009"
mkdir -p "$OUT/control"
cd "$REPO"
{
    echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  $(openssl version)"
    echo "sdk tree sha256 $(python3 "$HERE/../PYFT-008/tree_sha.py" sdk/python/src/nabedra_container_apps)"
    echo "uptime $(uptime)"
} | tee "$OUT/run.log"

echo "== real SDK: S7 in the background, S1 to S6 here ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --only S7 --out "$OUT/s7" >"$OUT/s7.log" 2>&1 &
S7=$!
python3 "$HERE/check.py" --only S1,S2,S3,S4,R4,S5,S6 --out "$OUT/main" 2>&1 | tee "$OUT/main.log" | tail -25 | tee -a "$OUT/run.log"
echo "exit code of S1 to S6: ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
wait "$S7"
echo "exit code of S7: $?" | tee -a "$OUT/run.log"
tail -3 "$OUT/s7.log" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

echo "== negative control: copies of the SDK that reconnect with the original cursor ==" | tee -a "$OUT/control/run.log"
for V in M2 M1; do
    D="$MUT/$V"
    rm -rf "$D" && mkdir -p "$D"
    cp -rL sdk/python/src "$D/src"
    find "$D/src" -name __pycache__ -prune -exec rm -rf {} +
    python3 "$HERE/mutate.py" "$D/src" "$V" | tee -a "$OUT/control/run.log"
    diff -u sdk/python/src/nabedra_container_apps/events.py "$D/src/nabedra_container_apps/events.py" | tee "$OUT/control/$V.diff" >>"$OUT/control/run.log"
    echo "mutant $V tree sha256 $(python3 "$HERE/../PYFT-008/tree_sha.py" "$D/src/nabedra_container_apps")" | tee -a "$OUT/control/run.log"
    NCA_SDK_SRC="$D/src" python3 "$HERE/check.py" --only S1,S2,S3 --out "$OUT/control/$V" 2>&1 | tee "$OUT/control/$V.log" | tail -4 | tee -a "$OUT/control/run.log"
    echo "exit code of $V: ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
done
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(empty above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
