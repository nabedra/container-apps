#!/usr/bin/env bash
# PYCOR-021: the check on the SDK of this clone (scripted part, then a live cluster of 3 controllers and a worker behind a
# recording proxy), then the same check on a copy of the SDK that names the result of jobs.run after the job.
# Usage: bash run.sh   (python3 = 3.14; about 25 minutes plus the cluster: needs ~/nca123/bin/live and Docker)
#   SKIP_UP=1 reuses a running cluster of the prefix; KEEP=1 leaves it up at the end (default: live clean).
#   LIVE_PREFIX=nca-bl-pycor021 LIVE_SUBNET_PREFIX=172.31.247 LIVE_CLONE=t5 NCA_BIN=~/nca123/rel/nca-99c364ed
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-021"
PARTS=${PARTS:-scripted,live}
TAG=${TAG:-pc21-}                       # prefix of the job ids; finished runs stay in the history, so a rerun needs another one
CTAG="${TAG%-}c-"                       # the control's prefix
if [ "${RERUN:-0}" = 1 ]; then OUT="$OUT/rerun"; fi   # RERUN=1 TAG=pc21r- PARTS=live: the rerun of the live part
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor021} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.247} LIVE_CLONE=${LIVE_CLONE:-t5}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
mkdir -p "$OUT/control"
cd "$REPO"
if [ "${SKIP_UP:-0}" != 1 ]; then
    ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
fi
tree_sha() { (cd "$1" && find nabedra_container_apps -name '*.py' | LC_ALL=C sort | while read -r f; do printf '%s\n' "$f"; cat "$f"; done | sha256sum | cut -d' ' -f1); }
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "sdk tree sha256 $(tree_sha sdk/python/src)"
  echo "uptime $(uptime)"
  echo "== check on the SDK of this clone =="
} | tee "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" --parts "$PARTS" --tag "$TAG" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pycor021.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/_jobs.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = "        return written_result(lambda: JobRun._from_wire(data))\n"
new = '        return written_result(lambda: JobRun._from_wire({**data, "id": job_id}))  # mutant: the run is named after the job\n'
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
{
  echo "== negative control: a copy of the SDK whose jobs.run names the result after the job =="
  diff -u sdk/python/src/nabedra_container_apps/_jobs.py "$TMP/src/nabedra_container_apps/_jobs.py"
  echo "control sdk tree sha256 $(tree_sha "$TMP/src")"
  echo "uptime $(uptime)"
} | tee "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control" --parts "$PARTS" --tag "$CTAG" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
if [ "${KEEP:-0}" != 1 ]; then
    ~/nca123/bin/live clean >/dev/null 2>&1
    rm -rf "$HOME/nca123/live-$LIVE_PREFIX"
fi
