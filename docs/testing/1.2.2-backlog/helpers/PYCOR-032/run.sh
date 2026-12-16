#!/usr/bin/env bash
# PYCOR-032: the check on the SDK of this clone (scripted part, then a live cluster of 3 controllers behind a recording
# proxy), then the same check on a copy of the SDK that never sends the confirm.
# Usage: bash run.sh   (python3 = 3.14; about 10 minutes plus the cluster: needs ~/nca123/bin/live and Docker)
#   LIVE_PREFIX=nca-bl-pycor032 LIVE_SUBNET_PREFIX=172.31.247 LIVE_CLONE=t5 NCA_BIN=~/nca123/rel/nca-99c364ed
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-032"
export LIVE_PREFIX=${LIVE_PREFIX:-nca-bl-pycor032} LIVE_SUBNET_PREFIX=${LIVE_SUBNET_PREFIX:-172.31.247} LIVE_CLONE=${LIVE_CLONE:-t5}
export NCA_BIN=${NCA_BIN:-$HOME/nca123/rel/nca-99c364ed}
mkdir -p "$OUT/control"
cd "$REPO"
if [ "${SKIP_UP:-0}" != 1 ]; then
    ~/nca123/bin/live prepare >/dev/null 2>&1 && ~/nca123/bin/live enroll >/dev/null 2>&1 || { echo "cluster did not come up" >&2; exit 2; }
fi
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
  echo "binary $NCA_BIN sha256 $(sha256sum "$NCA_BIN" | cut -d' ' -f1)"
  echo "uptime $(uptime)"
  echo "== check on the SDK of this clone =="
} | tee "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pycor032.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/_tokens.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '    transport.request("POST", f"/v3/tokens/{seg(token.id)}:confirm", {}, write="repeatable", redact=secrets)\n'
new = "    pass  # mutant: the confirm is never sent\n"
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
echo "== negative control: a copy of the SDK that never sends the confirm ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/_tokens.py "$TMP/src/nabedra_container_apps/_tokens.py" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
