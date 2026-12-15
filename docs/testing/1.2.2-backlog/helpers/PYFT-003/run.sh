#!/usr/bin/env bash
# PYFT-003: the check on the SDK of this clone, then the same check on two patched copies of the package.
# Usage: bash run.sh   (from anywhere; python3 = 3.14; about 30 minutes: the backoff between attempts is real time)
#   control 1: a copy whose transport generates a new Idempotency-Key for every attempt
#   control 2: a copy in which the read POST usage.costs is sent as a repeatable write (so it carries a key)
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYFT-003"
mkdir -p "$OUT/control1" "$OUT/control2"
cd "$REPO"
echo "commit $(git rev-parse HEAD)  python $(python3 --version 2>&1)  openssl $(openssl version)  uptime $(uptime)" | tee "$OUT/run.log"
echo "== check on the SDK of this clone ==" | tee -a "$OUT/run.log"
python3 "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
echo "exit code ${PIPESTATUS[0]}" | tee -a "$OUT/run.log"

PARTS="rows,writes,reads,leader,watch,entropy"   # the controls leave out the long exhaustion part

TMP="$(mktemp -d /tmp/nca-bl-pyft003.XXXXXX)"
control() {  # control NAME FILE OLD NEW
    local name="$1" file="$2" old="$3" new="$4"
    rm -rf "$TMP/$name"; mkdir -p "$TMP/$name"
    cp -rL sdk/python/src "$TMP/$name/src"
    find "$TMP/$name/src" -name __pycache__ -prune -exec rm -rf {} +
    OLD="$old" NEW="$new" python3 - "$TMP/$name/src/nabedra_container_apps/$file" <<'PY'
import os, sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old, new = os.environ["OLD"], os.environ["NEW"]
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
    echo "== negative control $name ==" | tee "$OUT/$name/run.log"
    diff -u "sdk/python/src/nabedra_container_apps/$file" "$TMP/$name/src/nabedra_container_apps/$file" | tee -a "$OUT/$name/run.log"
    NCA_SDK_SRC="$TMP/$name/src" python3 "$HERE/check.py" --out "$OUT/$name" --parts "$PARTS" 2>&1 | tee -a "$OUT/$name/run.log"
    echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/$name/run.log"
    rm -f "$OUT/$name/requests.jsonl.gz" "$OUT/$name/cases.tsv"
}

control control1 _transport.py \
    'answer = self._attempt(method, target, payload, key, if_match, deadline, stream, redact)' \
    'answer = self._attempt(method, target, payload, (uuid.uuid4().hex if write is not None else None), if_match, deadline, stream, redact)'
control control2 _usage.py \
    'self._transport.request("POST", "/v3/usage:costs", body, query=query)' \
    'self._transport.request("POST", "/v3/usage:costs", body, query=query, write="repeatable")'
rm -rf "$TMP"
echo "== git status of the product tree (must print nothing) ==" | tee -a "$OUT/run.log"
git status --short sdk daemon | tee -a "$OUT/run.log"
