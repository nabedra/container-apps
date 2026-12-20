#!/usr/bin/env bash
# IDM-204: the check on the product build, then the same check on the activate-at-creation mutant.
# Usage: bash run.sh        (about 40 minutes plus two cluster set-ups; needs ~/nca123/bin/mutant output at ~/nca123/rel/mut-IDM-204)
#   SKIP_UP=1 reuses a running cluster of the prefix (nca-bl-idm204, subnet 172.31.242, LIVE_CLONE=t11) for the product run.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/IDM-204"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-idm204} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.242} LIVE_CLONE=${LIVE_CLONE:-t11}
PRODUCT=${PRODUCT:-$HOME/nca123/rel/nca-2d68f36e}
MUTANT=${MUTANT:-$HOME/nca123/rel/mut-IDM-204}
mkdir -p "$OUT/control"
cd "$REPO"
header() {
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
  echo "binary $1 sha256 $(sha256sum "$1" | cut -d' ' -f1)"
  echo "uptime $(uptime)"
}
if [ "${SKIP_UP:-0}" != 1 ]; then
  NCA_BIN=$PRODUCT bash "$HERE/up.sh" up || { echo "cluster did not come up" >&2; exit 2; }
fi
{ header "$PRODUCT"; echo "== check on the product =="; } > "$OUT/run.log"
python3 "$HERE/check.py" --seeds 1-20 --out "$OUT" >> "$OUT/run.log" 2>&1
echo "exit code $?" >> "$OUT/run.log"
echo "uptime $(uptime)" >> "$OUT/run.log"
gzip -f "$OUT/run.log"
NCA_BIN=$PRODUCT bash "$HERE/up.sh" clean
{ header "$MUTANT"; cat "$HERE/activate-at-creation.patch"; echo "== check on the mutant =="; } > "$OUT/control/run.log"
NCA_BIN=$MUTANT bash "$HERE/up.sh" up || { echo "mutant cluster did not come up" >&2; exit 2; }
python3 "$HERE/check.py" --seeds 1-20 --control --out "$OUT/control" >> "$OUT/control/run.log" 2>&1
echo "exit code $? (must not be 0)" >> "$OUT/control/run.log"
echo "uptime $(uptime)" >> "$OUT/control/run.log"
gzip -f "$OUT/control/run.log"
NCA_BIN=$MUTANT bash "$HERE/up.sh" clean
git status --short sdk daemon
