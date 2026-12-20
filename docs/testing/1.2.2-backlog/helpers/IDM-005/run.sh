#!/usr/bin/env bash
# IDM-005: the check against the cluster of the product binary (mode `product`) or of the mutant (mode `control`).
#   bash run.sh product   # LIVE_PREFIX=nca-bl-idm005 LIVE_SUBNET_PREFIX=172.31.240 LIVE_CLONE=t8
#   bash run.sh control   # CONTROL=1 (apply.rs only, mut-IDM-005) or CONTROL=2 (apply.rs and deploy.rs, mut-IDM-005b); after `live clean`; the mutant is made with
#                         #   ~/nca123/bin/mutant helpers/IDM-005/ignore-request-hash.patch ~/nca123/rel/mut-IDM-005 2d68f36e
# Python 3.14 (the `python3` of the WSL login shell). Product binary: ~/nca123/rel/nca-2d68f36e (sha256 a7b7366b...).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-idm005} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240} LIVE_CLONE=${LIVE_CLONE:-t8}
MODE=${1:-product}
cd "$REPO"
if [ "$MODE" = product ]; then
    export NCA_BIN=$HOME/nca123/rel/nca-2d68f36e
    OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/IDM-005"
    ARGS="--out $OUT --tag p --parts ${PARTS:-1,2,3}"
else
    N=${CONTROL:-1}; SUF=$([ "$N" = 2 ] && echo b || echo "")
    export NCA_BIN=$HOME/nca123/rel/mut-IDM-005$SUF
    OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/IDM-005/control$N"
    ARGS="--out $OUT --tag c$N --parts ${PARTS:-1,2}"
    ~/nca123/bin/live clean >/dev/null 2>&1
    ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
fi
mkdir -p "$OUT"
LOG="$OUT/run.log"
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
  echo "mode $MODE binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "uptime $(uptime)"
} | tee "$LOG"
# shellcheck disable=SC2086
python3 "$HERE/check.py" $ARGS 2>&1 | tee -a "$LOG"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$LOG"
echo "uptime $(uptime)" | tee -a "$LOG"
git status --short sdk daemon aws-handler | tee -a "$LOG"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$LOG"
