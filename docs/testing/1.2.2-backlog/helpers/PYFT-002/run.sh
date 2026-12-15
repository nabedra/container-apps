#!/usr/bin/env bash
# PYFT-002: the check on the SDK of this clone (54 cases, 8 at a time, about 20 minutes: the 120 s cases wait out the
# 5 minute cap), then the 5 s cases on a patched copy whose reads are bounded one by one but not as a whole answer.
# Usage: bash run.sh   (python3 = 3.14; needs sudo for one nftables rule that drops packets to 127.0.0.77, removed on exit)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-002"
mkdir -p "$OUT/control"
cd "$REPO"

export NCA_BLACKHOLE=127.0.0.77
TABLE=nca_bl_pyft002
cleanup() { sudo nft delete table ip $TABLE 2>/dev/null; }
trap cleanup EXIT
cleanup
sudo nft add table ip $TABLE || exit 2
sudo nft add chain ip $TABLE out '{ type filter hook output priority 0; policy accept; }' || exit 2
sudo nft add rule ip $TABLE out ip daddr $NCA_BLACKHOLE drop || exit 2
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)"
  echo "blackhole: nftables table 'ip $TABLE', chain out (output hook): ip daddr $NCA_BLACKHOLE drop; removed at exit"
  sudo nft list table ip $TABLE
  echo "uptime $(uptime)"
  echo "== check on the SDK of this clone =="
} | tee "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pyft002.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/_transport.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = '        """Reads more bytes into the buffer; ``False`` on EOF."""\n'
new = old + "        deadline = time.monotonic() + 6.0  # mutant: each socket read is bounded by itself, not by the attempt\n"
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
echo "== negative control: a copy of the package whose every read of the answer waits at most 6 s, whatever the attempt deadline ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/_transport.py "$TMP/src/nabedra_container_apps/_transport.py" | tee -a "$OUT/control/run.log"
mkdir -p "$OUT/control/out"
NCA_SDK_SRC="$TMP/src" python3 "$HERE/check.py" --timeouts 5s --watchdog 60 --out "$OUT/control/out" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
