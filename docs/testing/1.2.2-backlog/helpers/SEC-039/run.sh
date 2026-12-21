#!/usr/bin/env bash
# SEC-039: one run on a live cluster, then the judgement. Usage: run.sh OUTDIR product|control
# Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE exported and `live prepare && live enroll` done (for `control` with
# NCA_BIN=the mutant daemon built from signing-mutants.patch). Exit status: product, check.py's (0 when every group holds);
# control, 0 when the three judgements fail where EXPECTATIONS.md says they must.
set -uo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../../../.." && pwd)"
OUT="$(realpath -m "${1:?output directory}")"
MODE="${2:?product|control}"
: "${LIVE_PREFIX:?}" "${LIVE_SUBNET_PREFIX:?}"
rm -rf "$OUT"
mkdir -p "$OUT"
sha256sum "$HOME/nca123/live-$LIVE_PREFIX/nca" | cut -d' ' -f1 >"$OUT/binary.sha256"
python3 "$HERE/run.py" "$OUT" "$MODE" 2>&1 | tee "$OUT/run.log"
[ "${PIPESTATUS[0]}" = 0 ] || exit 2
SDK="$REPO/sdk/python/src"
if [ "$MODE" = product ]; then
    python3 "$HERE/check.py" "$OUT" sec039 "$SDK" product 2>&1 | tail -n 20
    exit "${PIPESTATUS[0]}"
fi
# control: the same check.py on the two mutant webhooks; the third judgement uses a copy of the SDK (never the tree)
COPY="$(mktemp -d "${TMPDIR:-/tmp}/sec039-sdk.XXXXXX")"
cp -rL "$SDK/nabedra_container_apps" "$COPY/"
python3 - "$COPY/nabedra_container_apps/webhook.py" <<'PY'
import sys
p = sys.argv[1]
s = open(p).read()
old = 'hmac.new(key, timestamp.encode("ascii") + b"." + raw, hashlib.sha256)'
assert s.count(old) == 1
open(p, "w").write(s.replace(old, "hmac.new(key, raw, hashlib.sha256)"))
PY
diff -u "$SDK/nabedra_container_apps/webhook.py" "$COPY/nabedra_container_apps/webhook.py" >"$OUT/sdk-copy.diff"
python3 "$HERE/check.py" "$OUT" sec039-reser "$SDK" reser-sdk 2>&1 | tail -n 20; r1=${PIPESTATUS[0]}
python3 "$HERE/check.py" "$OUT" sec039-nots "$SDK" nots-sdk 2>&1 | tail -n 20; r2=${PIPESTATUS[0]}
python3 "$HERE/check.py" "$OUT" sec039-nots "$COPY" nots-matching-verifier 2>&1 | tail -n 20; r3=${PIPESTATUS[0]}
rm -rf "$COPY"
echo "control exit codes (1 = the check failed, as the record demands): reser $r1, nots $r2, nots with matching verifier $r3"
git -C "$REPO" diff --stat -- sdk daemon | tail -n 3
[ "$r1" = 1 ] && [ "$r2" = 1 ] && [ "$r3" = 1 ]
