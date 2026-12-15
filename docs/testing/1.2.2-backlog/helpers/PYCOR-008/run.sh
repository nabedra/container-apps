#!/usr/bin/env bash
# PYCOR-008: the check on the SDK of this clone, then the same check on three patched copies of the package:
# CPU written as millicores, memory written as the text of the caller, an image reference re-spelled.
# Usage: bash run.sh   (from anywhere; python3 = 3.14)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-008"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)  uptime $(uptime)" | tee "$OUT/run.log"
(cd sdk/python/src && find . -name '*.py' | sort | xargs sha256sum | sha256sum) | sed 's/^/package source sha256 (file list of sha256s): /' | tee -a "$OUT/run.log"

echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

mutant() {  # name, old line fragment, new fragment
  local name="$1" old="$2" new="$3"
  local log="$OUT/control/$name.log" tmp
  tmp="$(mktemp -d /tmp/nca-bl-pycor008.XXXXXX)"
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
  diff -u sdk/python/src/nabedra_container_apps/specs.py "$tmp/src/nabedra_container_apps/specs.py" | tee -a "$log"
  NCA_SDK_SRC="$tmp/src" python3 "$HERE/check.py" --out "$tmp/out" > "$tmp/run.out" 2>&1
  local code=$?
  cat "$tmp/run.out" >> "$log"
  grep -v '^FAIL' "$tmp/run.out"
  echo "failing rows: $(grep -c '^FAIL' "$tmp/run.out"); first lines:"
  grep '^FAIL' "$tmp/run.out" | head -3 | cut -c1-200
  echo "exit code $code (must not be 0)" | tee -a "$log"
  rm -rf "$tmp"
}
mutant cpu-millicores '"reserved_cpu": self.reserved_cpu, "max_cpu": self.max_cpu,' \
  '"reserved_cpu": round(self.reserved_cpu * 1000), "max_cpu": None if self.max_cpu is None else round(self.max_cpu * 1000),'
mutant memory-text '"reserved_memory": parse_size(self.reserved_memory),' '"reserved_memory": self.reserved_memory,'
mutant image-respelled '"image": self.image.to_dict() if isinstance(self.image, PrivateImage) else self.image,' \
  '"image": self.image.to_dict() if isinstance(self.image, PrivateImage) else _normalize_image(self.image),'
