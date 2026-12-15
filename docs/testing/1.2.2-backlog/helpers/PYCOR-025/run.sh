#!/usr/bin/env bash
# PYCOR-025: the check on the SDK of this clone, then the same check on a patched copy of the package in which the
# trailing-hyphen part of the DNS label check is removed (the negative control of the record).
# Usage: bash run.sh   (from anywhere; python3 = 3.14)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-025"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)  uptime $(uptime)" | tee "$OUT/run.log"
(cd sdk/python/src && find . -name '*.py' | sort | xargs sha256sum | sha256sum) | sed 's/^/package source sha256 (file list of sha256s): /' | tee -a "$OUT/run.log"

echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

mutant() {  # name, old fragment, new fragment
  local name="$1" old="$2" new="$3"
  local log="$OUT/control/$name.log" tmp
  tmp="$(mktemp -d /tmp/nca-bl-pycor025.XXXXXX)"
  cp -rL sdk/python/src "$tmp/src"
  find "$tmp/src" -name __pycache__ -prune -exec rm -rf {} +
  python3 - "$tmp/src/nabedra_container_apps/specs.py" "$old" "$new" <<'PY'
import sys
path, old, new = sys.argv[1:]
text = open(path, encoding="utf-8").read()
assert text.count(old) == 1, (old, text.count(old))
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
  echo "== negative control $name ==" | tee "$log"
  echo "uptime $(uptime)" | tee -a "$log"
  diff -u sdk/python/src/nabedra_container_apps/specs.py "$tmp/src/nabedra_container_apps/specs.py" | tee -a "$log"
  NCA_SDK_SRC="$tmp/src" python3 "$HERE/check.py" --out "$tmp/out" > "$tmp/run.out" 2>&1
  local code=$?
  cat "$tmp/run.out" >> "$log"
  grep -v '^FAIL\|^INFO' "$tmp/run.out"
  # rows that fail on the copy and not on the real package
  grep '^FAIL row' "$tmp/run.out" | sed 's/^FAIL row [0-9]* //' | sort > "$tmp/mut.fail"
  grep '^FAIL row' "$OUT/run.log" | sed 's/^FAIL row [0-9]* //' | sort > "$tmp/base.fail"
  comm -13 "$tmp/base.fail" "$tmp/mut.fail" > "$OUT/control/$name.new-failures.txt"
  echo "failing rows on the copy: $(grep -c '^FAIL row' "$tmp/run.out"), on the real package: $(grep -c '^FAIL row' "$OUT/run.log"), new on the copy: $(wc -l < "$OUT/control/$name.new-failures.txt")"
  echo "first new failures:"; head -4 "$OUT/control/$name.new-failures.txt" | cut -c1-330
  echo "exit code $code (must not be 0)" | tee -a "$log"
  gzip -c "$tmp/out/table.tsv" > "$OUT/control/$name.table.tsv.gz"
  rm -rf "$tmp"
}
mutant trailing-hyphen '_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?")' '_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]*)?")'
