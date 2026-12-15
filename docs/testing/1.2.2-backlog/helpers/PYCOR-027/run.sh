#!/usr/bin/env bash
# PYCOR-027: the check on the SDK of this clone, then the same check on patched copies of the package (the negative control
# of the record: a float price is accepted; three more: a bool is accepted as a count, a plain string is accepted as a
# webhook secret and sent, min=0 is accepted for an app with no route and no external total rule; and the two fixes of attempt 2
# put back: a null match refused by from_dict, an ordinary webhook refusing overlapping events).
# Usage: bash run.sh   (from anywhere; python3 = 3.14)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-027"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)  uptime $(uptime)" | tee "$OUT/run.log"
(cd sdk/python/src && find . -name '*.py' | sort | xargs sha256sum | sha256sum) | sed 's/^/package source sha256 (file list of sha256s): /' | tee -a "$OUT/run.log"

echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

mutant() {  # name, then pairs: old fragment, new fragment (each old fragment must occur once in specs.py)
  local name="$1"; shift
  local log="$OUT/control/$name.log" tmp
  tmp="$(mktemp -d /tmp/nca-bl-pycor027.XXXXXX)"
  cp -rL sdk/python/src "$tmp/src"
  find "$tmp/src" -name __pycache__ -prune -exec rm -rf {} +
  python3 - "$tmp/src/nabedra_container_apps/specs.py" "$@" <<'PY'
import sys
path, *pairs = sys.argv[1:]
text = open(path, encoding="utf-8").read()
for old, new in zip(pairs[::2], pairs[1::2]):
    assert text.count(old) == 1, (old, text.count(old))
    text = text.replace(old, new)
open(path, "w", encoding="utf-8").write(text)
PY
  echo "== negative control $name ==" | tee "$log"
  diff -u sdk/python/src/nabedra_container_apps/specs.py "$tmp/src/nabedra_container_apps/specs.py" | tee -a "$log"
  NCA_SDK_SRC="$tmp/src" python3 "$HERE/check.py" --out "$tmp/out" > "$tmp/run.out" 2>&1
  local code=$?
  cat "$tmp/run.out" >> "$log"
  grep -v '^FAIL row\|^INFO row' "$tmp/run.out"
  grep '^FAIL row' "$tmp/run.out" | sed 's/^FAIL row [0-9]* //' | sort > "$tmp/mut.fail"
  grep '^FAIL row' "$OUT/run.log" | sed 's/^FAIL row [0-9]* //' | sort > "$tmp/base.fail"
  comm -13 "$tmp/base.fail" "$tmp/mut.fail" > "$OUT/control/$name.new-failures.txt"
  echo "failing rule rows on the copy: $(grep -c '^FAIL row' "$tmp/run.out"), on the real package: $(grep -c '^FAIL row' "$OUT/run.log"), new on the copy: $(wc -l < "$OUT/control/$name.new-failures.txt")"
  echo "first new failures:"; head -3 "$OUT/control/$name.new-failures.txt" | cut -c1-420
  echo "exit code $code (must not be 0)" | tee -a "$log"
  rm -rf "$tmp"
}
mutant float-price \
  $'def _check_price(value: object, path: str) -> str:\n' \
  $'def _check_price(value: object, path: str) -> str:\n    if isinstance(value, float):\n        return value  # mutant: a float price is accepted\n'
mutant bool-count \
  $'    if not isinstance(value, int) or isinstance(value, bool):\n        raise invalid(path, "must be an integer")' \
  $'    if not isinstance(value, int):  # mutant: a bool is an int\n        raise invalid(path, "must be an integer")'
mutant plain-secret \
  $'        if not isinstance(secret, Secret):\n            raise invalid("secret", "must be a Secret reference")' \
  $'        if False:  # mutant: any value is a secret\n            raise invalid("secret", "must be a Secret reference")' \
  $'"secret": self.secret.to_dict(),\n                "infrastructure"' \
  $'"secret": self.secret if isinstance(self.secret, str) else self.secret.to_dict(),\n                "infrastructure"'
mutant min-zero-no-route \
  $'if scale.min == 0 and not ingress and not any(' \
  $'if False and scale.min == 0 and not ingress and not any('
mutant match-null-refused \
  $'        match = fields.get("match")  # admin API v2 section 7.5: null is the empty match' \
  $'        match = fields.optional("match")'
mutant webhook-overlap-refused \
  $'overlap=infrastructure is True)' \
  $'overlap=True)'
