#!/usr/bin/env bash
# PYCOR-035: the check on the SDK of this clone against a live cluster (3 controllers + 1 worker), then the same check on a
# copy of the SDK whose deploy body carries a random nonce (the negative control).
# Usage: bash run.sh   (python3 = 3.14; about 30 minutes plus the cluster: needs ~/nca123/bin/live and Docker)
#   SKIP_UP=1 reuses a running cluster of the prefix; KEEP=1 leaves it up at the end (default: live clean).
#   LIVE_PREFIX=nca-bl-pycor035 LIVE_SUBNET_PREFIX=172.31.247 LIVE_CLONE=t5 NCA_BIN=~/nca123/rel/nca-99c364ed
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-035"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor035} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.247} LIVE_CLONE=${LIVE_CLONE:-t5}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
PARTS=${PARTS:-a,w,d,k,j,b}
if [ "${RERUN:-0}" = 1 ]; then OUT="$OUT/rerun"; fi   # RERUN=1 PARTS=k,b: one rerun of the parts that read the event log
mkdir -p "$OUT/control"
cd "$REPO"
if [ "${SKIP_UP:-0}" != 1 ]; then
    ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
fi
tree_sha() { (cd "$1" && find nabedra_container_apps -name '*.py' | LC_ALL=C sort | while read -r f; do printf '%s\n' "$f"; cat "$f"; done | sha256sum | cut -d' ' -f1); }
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)"
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "sdk tree sha256 $(tree_sha sdk/python/src)"
  echo "uptime $(uptime)"
  echo "== check on the SDK of this clone =="
} | tee "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" --tag eq --parts "$PARTS" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pycor035.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/cluster.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '                entries.append({"kind": kind, "spec": resource.to_dict()})\n'
new = (
    '                spec = resource.to_dict()\n'
    '                if kind in ("app", "job"):\n'
    '                    import uuid as _uuid  # mutant: a random nonce in a label of every body\n'
    '                    spec["labels"] = {**spec.get("labels", {}), "nonce": _uuid.uuid4().hex}\n'
    '                entries.append({"kind": kind, "spec": spec})\n'
)
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
{
  echo "== negative control: a copy of the SDK whose deploy body carries a random nonce label =="
  diff -u sdk/python/src/nabedra_container_apps/cluster.py "$TMP/src/nabedra_container_apps/cluster.py"
  echo "control sdk tree sha256 $(tree_sha "$TMP/src")"
  echo "uptime $(uptime)"
} | tee "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control" --tag ct --parts "$PARTS" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
if [ "${KEEP:-0}" != 1 ]; then
    ~/nca123/bin/live clean >/dev/null 2>&1
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
fi
