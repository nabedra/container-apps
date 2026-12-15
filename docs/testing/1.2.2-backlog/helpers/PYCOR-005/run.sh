#!/usr/bin/env bash
# PYCOR-005: the check on the SDK of this clone, then on two patched copies of the package (cp -rL, never the clone):
#   job-timeout  Job.to_dict drops `timeout` (the record's negative control, Handler.timeout on 1.1)
#   deploy-drop  cluster.deploy sends a spec without `labels` (shows phase B sees a body that differs from the argument)
# Usage: bash run.sh   (from anywhere; python3 = 3.14). The live part is run_live.sh.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-005"
mkdir -p "$OUT/control"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)  uptime $(uptime)" | tee "$OUT/run.log"

echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

mutant() {  # name, file under the package, old fragment, new fragment
  local name="$1" file="$2" old="$3" new="$4"
  local log="$OUT/control/$name.log" tmp
  tmp="$(mktemp -d /tmp/nca-bl-pycor005.XXXXXX)"
  cp -rL sdk/python/src "$tmp/src"
  find "$tmp/src" -name __pycache__ -prune -exec rm -rf {} +
  python3 - "$tmp/src/nabedra_container_apps/$file" "$old" "$new" <<'PY'
import sys
path, old, new = sys.argv[1:]
text = open(path, encoding="utf-8").read()
assert text.count(old) == 1, (old, text.count(old))
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
  echo "== negative control $name ==" | tee "$log"
  diff -u "sdk/python/src/nabedra_container_apps/$file" "$tmp/src/nabedra_container_apps/$file" | tee -a "$log"
  NCA_SDK_SRC="$tmp/src" python3 "$HERE/check.py" --out "$tmp/out" > "$tmp/run.out" 2>&1
  local code=$?
  cat "$tmp/run.out" >> "$log"
  echo "failing rows: $(grep -c '^FAIL' "$tmp/run.out"); first lines:"
  grep '^FAIL' "$tmp/run.out" | head -4 | cut -c1-220
  tail -1 "$tmp/run.out"
  echo "exit code $code (must not be 0)" | tee -a "$log"
  rm -rf "$tmp"
}
mutant job-timeout specs.py '        data["timeout"] = parse_duration_ms(self.timeout)
' ''
mutant deploy-drop cluster.py 'entries.append({"kind": kind, "spec": resource.to_dict()})' \
  'entries.append({"kind": kind, "spec": {k: v for k, v in resource.to_dict().items() if k != "labels"}})'
echo "== git diff of the clone after the controls (must be empty) =="
git diff --stat -- sdk daemon aws-handler | tee -a "$OUT/run.log"
