#!/usr/bin/env bash
# IDM-201: the check against the cluster of the product binary (mode `product`), or against the mutant (mode `control`).
#   bash run.sh product   # cluster must be up: LIVE_PREFIX=nca-bl-idm201 LIVE_SUBNET_PREFIX=172.31.235 LIVE_CLONE=t2 ~/nca123/bin/live prepare && live enroll
#   bash run.sh control   # after `live clean`: builds nothing; the mutant is made with
#                         #   ~/nca123/bin/mutant helpers/IDM-201/increment-generation.patch ~/nca123/rel/mut-IDM-201 9aa443fe
#                         # and the cluster is brought up here with NCA_BIN=~/nca123/rel/mut-IDM-201
# Python 3.14 (the `python3` of the WSL login shell). Product binary: ~/nca123/rel/nca-9aa443fe (sha256 b39d8312...).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/IDM-201${OUTSUB:+/$OUTSUB}"   # OUTSUB=name: a rerun keeps its own folder
TAG=${TAG:-i2}
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-idm201} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.235} LIVE_CLONE=${LIVE_CLONE:-t2}
MODE=${1:-product}
cd "$REPO"
tree_sha() { (cd "$1" && find nabedra_container_apps -name '*.py' | LC_ALL=C sort | while read -r f; do printf '%s\n' "$f"; cat "$f"; done | sha256sum | cut -d' ' -f1); }
if [ "$MODE" = product ]; then
    export NCA_BIN=$HOME/nca123/rel/nca-9aa443fe
    mkdir -p "$OUT"
    LOG="$OUT/run.log"
    ARGS="--out $OUT --tag $TAG --parts ${PARTS:-1,2,3,4,5,6}"
else
    export NCA_BIN=$HOME/nca123/rel/mut-IDM-201
    mkdir -p "$OUT/control"
    LOG="$OUT/control/run.log"
    ARGS="--out $OUT/control --tag $TAG --control --parts ${PARTS:-1,5}"
    ~/nca123/bin/live clean >/dev/null 2>&1
    ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
fi
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
  echo "mode $MODE binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "sdk tree sha256 $(tree_sha sdk/python/src)"
  echo "uptime $(uptime)"
} | tee "$LOG"
# shellcheck disable=SC2086
python3 "$HERE/check.py" $ARGS 2>&1 | tee -a "$LOG"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$LOG"
echo "uptime $(uptime)" | tee -a "$LOG"
git status --short sdk daemon aws-handler | tee -a "$LOG"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$LOG"
