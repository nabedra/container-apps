#!/usr/bin/env bash
# PYSEC-003, scripted part: check.py on the SDK of this clone under strace (every connect() of the process), then the
# same check on a copy of the SDK whose opener follows redirects (the negative control, mut-PYSEC-003).
# Expected before the run: the real package exits 0, strace shows connect() to 127.0.0.1:P1 only and as many as L1 accepted.
# The control exits 1: every case that has a Location (A forms except `none` and `empty`, all of B, C and E, D) fails
# because L2, L3 or L1 receives a further request; the cases with no or an empty Location still pass; strace on the
# control shows connect() calls to 127.0.0.2:P2 and 127.0.0.1:P3.
# Usage: bash run.sh   (python3 = 3.14 with strace; about 2 minutes)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYSEC-003"
mkdir -p "$OUT/control"
cd "$REPO"
{
  echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)  $(strace -V | head -1)"
  echo "sdk tree sha256 $(cd sdk/python/src/nabedra_container_apps && find . -name '*.py' | LC_ALL=C sort | xargs sha256sum | sha256sum | cut -c1-64)"
  echo "uptime $(uptime)"
  echo "== check on the SDK of this clone =="
} | tee "$OUT/run.log"
strace -f -qq -e trace=connect -o "$OUT/strace.txt" python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
python3 "$HERE/strace_summary.py" "$OUT/strace.txt" "$OUT/ports.json" | tee -a "$OUT/run.log"
echo "strace summary exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/run.log"

TMP="$(mktemp -d /tmp/nca-bl-pysec003.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/_transport.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = """            if 300 <= status < 400:
                raise self.mask_error("""
new = """            if 300 <= status < 400:
                location = answer.headers.get("location")
                self._hops = getattr(self, "_hops", 0) + 1
                if location and self._hops <= 5:  # mutant: follow the redirect
                    from urllib.parse import urlsplit
                    parts = urlsplit(location)
                    if parts.netloc:
                        self._endpoint = parse_endpoint(parts.netloc)
                    target = parts.path + ("?" + parts.query if parts.query else "")
                    path = parts.path
                    with self._lock:
                        for idle in self._idle:
                            idle.close()
                        self._idle.clear()
                    continue
                raise self.mask_error("""
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
echo "== negative control: a copy of the package whose opener follows redirects ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/_transport.py "$TMP/src/nabedra_container_apps/_transport.py" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" strace -f -qq -e trace=connect -o "$OUT/control/strace.txt" python3 "$HERE/check.py" --out "$OUT/control" 2>&1 | tail -n 400 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
python3 "$HERE/strace_summary.py" "$OUT/control/strace.txt" "$OUT/control/ports.json" | tee -a "$OUT/control/run.log"
echo "uptime $(uptime)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git status --short sdk daemon | tee -a "$OUT/control/run.log"
echo "(an empty list above: the product tree is unchanged)" | tee -a "$OUT/control/run.log"
