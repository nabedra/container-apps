#!/usr/bin/env bash
# COR-022: the check against the cluster of the product binary (mode `product`), or against the mutant (mode `control`).
#   bash run.sh product   # brings the cluster up itself (prefix nca-bl-cor022, subnet 172.31.252, clone t4) unless SKIP_UP=1
#   bash run.sh control   # the mutant is made first:
#                         #   ~/nca123/bin/mutant helpers/COR-022/scale-only-no-revision.patch ~/nca123/rel/mut-COR-022 2b0f1eaa
# Python 3.14 (the `python3` of the WSL login shell). Product binary: ~/nca123/rel/nca-2b0f1eaa (sha256 98e439d5...).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-cor022} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.252} LIVE_CLONE=${LIVE_CLONE:-t4}
MODE=${1:-product}
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/COR-022"
cd "$REPO"
tree_sha() { (cd "$1" && find nabedra_container_apps -name '*.py' | LC_ALL=C sort | while read -r f; do printf '%s\n' "$f"; cat "$f"; done | sha256sum | cut -d' ' -f1); }
if [ "$MODE" = product ]; then
    export NCA_BIN=$HOME/nca123/rel/nca-2b0f1eaa
    LOG="$OUT/run.log"; ARGS="--out $OUT"
else
    export NCA_BIN=$HOME/nca123/rel/mut-COR-022
    OUT="$OUT/control"; LOG="$OUT/run.log"; ARGS="--out $OUT --control"
fi
mkdir -p "$OUT"
if [ -z "${SKIP_UP:-}" ]; then
    ~/nca123/bin/live clean >/dev/null 2>&1
    nice -n 19 ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
fi
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
  echo "mode $MODE binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "sdk tree sha256 $(tree_sha sdk/python/src)"
  echo "daemon source diff against 2b0f1eaa: $(git diff --stat 2b0f1eaa -- daemon | wc -l) lines"
  echo "uptime $(uptime)"
} | tee "$LOG"
# shellcheck disable=SC2086
python3 "$HERE/check.py" $ARGS 2>&1 | tee -a "$LOG"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$LOG"
echo "uptime $(uptime)" | tee -a "$LOG"
git status --short sdk daemon aws-handler | tee -a "$LOG"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$LOG"
