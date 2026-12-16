#!/usr/bin/env bash
# PYFT-013: the check on the SDK of this clone against a live cluster of 3 controllers (+1 worker) on release nca-99c364ed
# behind six dropping proxies, then the same check (phases A and B) on a copy of the SDK that makes a new Idempotency-Key for
# every attempt.
# Usage: bash run.sh        (python3 = 3.14; about 20 minutes plus the cluster; needs ~/nca123/bin/live and Docker)
#   SKIP_UP=1 reuses a running cluster of the prefix (nca-bl-pyft013, subnet 172.31.235, LIVE_CLONE=t2).
# Leaves nothing behind: `live clean` at the end, the SDK copy is removed.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-013"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pyft013} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.235} LIVE_CLONE=${LIVE_CLONE:-t2}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
# resource names carry the tag: a second run on the same cluster needs other tags (TAG_MAIN, TAG_CONTROL)
TAG_MAIN=${TAG_MAIN:-a}
TAG_CONTROL=${TAG_CONTROL:-c}
mkdir -p "$OUT/control"
cd "$REPO"
if [ "${SKIP_UP:-0}" != 1 ]; then
    ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
fi
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "uptime $(uptime)"
  echo "== check on the SDK of this clone =="
} | tee "$OUT/run.log"
python3 "$HERE/check.py" --tag "$TAG_MAIN" --parts A,B,C --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pyft013.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 "$HERE/mutate.py" "$TMP/src/nabedra_container_apps" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/_transport.py "$TMP/src/nabedra_container_apps/_transport.py" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --tag "$TAG_CONTROL" --parts A,B --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
