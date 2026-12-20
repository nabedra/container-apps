#!/usr/bin/env bash
# COR-029: the check against the cluster of the product binary (mode `product`), or against the mutant (mode `control`).
#   bash run.sh product   # cluster up first:
#       export LIVE_PREFIX=nca-bl-cor029 LIVE_SUBNET_PREFIX=172.31.240 LIVE_CLONE=t6 NCA_BIN=$HOME/nca123/rel/nca-2b0f1eaa
#       ~/nca123/bin/live prepare && ~/nca123/bin/live enroll
#   bash run.sh control   # the mutant is made with
#       ~/nca123/bin/mutant helpers/COR-029/double-bump.patch ~/nca123/rel/mut-COR-029 2b0f1eaa
#       and the cluster is brought up here after `live clean` with NCA_BIN=~/nca123/rel/mut-COR-029
# OUTSUB=name keeps a rerun in its own folder; TAG changes the app ids (a pilot uses another tag); SEEDS=1-20.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/COR-029${OUTSUB:+/$OUTSUB}"
TAG=${TAG:-c29}
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor029} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.240} LIVE_CLONE=${LIVE_CLONE:-t6}
MODE=${1:-product}
cd "$REPO"
tree_sha() { (cd "$1" && find nabedra_container_apps -name '*.py' | LC_ALL=C sort | while read -r f; do printf '%s\n' "$f"; cat "$f"; done | sha256sum | cut -d' ' -f1); }
if [ "$MODE" = product ]; then
    export NCA_BIN=$HOME/nca123/rel/nca-2b0f1eaa
    mkdir -p "$OUT"
    LOG="$OUT/run.log"
else
    export NCA_BIN=$HOME/nca123/rel/mut-COR-029
    OUT="$OUT/control"
    mkdir -p "$OUT"
    LOG="$OUT/run.log"
    ~/nca123/bin/live clean >/dev/null 2>&1
    ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
fi
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
  echo "mode $MODE binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "sdk tree sha256 $(tree_sha sdk/python/src)"
  echo "uptime $(uptime)"
} | tee "$LOG"
python3 "$HERE/check.py" --out "$OUT" --tag "$TAG" --seeds "${SEEDS:-1-20}" 2>&1 | tee -a "$LOG"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$LOG"
echo "uptime $(uptime)" | tee -a "$LOG"
git status --short sdk daemon aws-handler | tee -a "$LOG"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$LOG"
