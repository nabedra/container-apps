#!/usr/bin/env bash
# PYCOR-028: the offline check on the SDK of this clone with Python 3.11, 3.12, 3.13 and 3.14 (one process each),
# then on a patched copy that parses `timestamp` as naive local time (Python 3.14 only).
# The recorded inputs are fixtures/deliveries.jsonl and evidence/assets/PYCOR-028/watch.jsonl (made by live.sh).
# Usage: bash run.sh   (from anywhere; in-process, no network). TZ is set to a zone with a UTC offset so that
# "local time" and UTC differ.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$REPO/docs/testing/1.2.2-backlog/evidence/assets/PYCOR-028"
mkdir -p "$OUT/control"
cd "$REPO"
export TZ=America/New_York
echo "commit $(git rev-parse HEAD)  uptime:$(uptime)" | tee "$OUT/run.log"
status=0
for v in 3.11 3.12 3.13 3.14; do
    case $v in 3.14) py=/usr/bin/python3 ;; *) py=$HOME/.local/bin/python$v ;; esac
    echo "== check on the SDK of this clone, python $v ==" | tee -a "$OUT/run.log"
    "$py" "$HERE/check.py" --out "$OUT" 2>&1 | tee -a "$OUT/run.log"
    rc=${PIPESTATUS[0]}
    echo "exit code $rc" | tee -a "$OUT/run.log"
    [ "$rc" = 0 ] || status=1
done

TMP="$(mktemp -d /tmp/nca-bl-pycor028.XXXXXX)"
cp -rL sdk/python/src "$TMP/src"
find "$TMP/src" -name __pycache__ -prune -exec rm -rf {} +
python3 - "$TMP/src/nabedra_container_apps/events.py" <<'PY'
import sys
path = sys.argv[1]
text = open(path, encoding="utf-8").read()
old = 'timestamp=datetime_from_ms(data.get("timestamp"), path=f"{path}.timestamp"),'
new = 'timestamp=datetime.fromtimestamp(datetime_from_ms(data.get("timestamp"), path=f"{path}.timestamp").timestamp()),'
assert text.count(old) == 1, text.count(old)
open(path, "w", encoding="utf-8").write(text.replace(old, new))
PY
echo "== negative control: a copy of the package that parses timestamp as naive local time (python 3.14) ==" | tee "$OUT/control/run.log"
diff -u sdk/python/src/nabedra_container_apps/events.py "$TMP/src/nabedra_container_apps/events.py" | tee -a "$OUT/control/run.log"
NCA_SDK_SRC="$TMP/src" /usr/bin/python3 "$HERE/check.py" --out "$OUT/control" 2>&1 | tee -a "$OUT/control/run.log"
echo "exit code ${PIPESTATUS[0]} (must not be 0)" | tee -a "$OUT/control/run.log"
rm -rf "$TMP"
git diff --stat -- sdk daemon | tee -a "$OUT/run.log"
exit $status
