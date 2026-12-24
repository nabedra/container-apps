#!/usr/bin/env bash
# VNET-004 with its sentence (2). The row has no bound in time, so the usual machine. AppArmor's profile of
# `wg` is Ubuntu 26.04's own, loaded by scripts/run/host.sh for a product that hands `wg` no key file.
# minutes: 60
# build: before 8a44782f
# build: old 5deee38c
#
# `before` is the negative control. `old` is release/1.2.5 as users run it, the release the update part starts
# from; the commit's own build is the product. VNET_SMOKE=1 (helpers/SMOKEVPQ-1) is not the check: the part on
# machines without `wg` once, to see that it runs and finds what it reads. VNET_SMOKE=parts
# (helpers/SMOKEVNET-1): the parts `form` and `update` once, the same way.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../../../../.." && pwd)
old=$NCA_BIN_old new=$NCA_BIN

fix=$root/docs/testing/1.2.4/daemon/helpers/shared/final
# shellcheck source=docs/testing/1.2.4/daemon/helpers/shared/final/aws.sh
source "$fix/aws.sh"
UPD=$HOME/nca127/rel/vnet
own_key "$old" "$UPD/A" || exit 1
own_key "$new" "$UPD/B" || exit 1
before=$("$UPD/A" --version | awk '{print $NF}')
after=$("$UPD/B" --version | awk '{print $NF}')
bash "$fix/releases.sh" sign "$UPD/A" "$before" "$UPD/release-A" --updates-from || exit 1
bash "$fix/releases.sh" sign "$UPD/B" "$after" "$UPD/release-B" --updates-from "$before" || exit 1

export VNET_PRODUCT_BIN=$NCA_BIN VNET_CONTROL_BIN=$NCA_BIN_before
export VNET_UPD=$UPD VNET_TEST_KEY=$HOME/nca127/keys/test.key
mkdir -p "$RECORD_OUT"
: >"$RECORD_OUT/results.txt"
if [ "${VNET_SMOKE:-}" = parts ]; then
    missing=0
    for part in form update; do
        bash "$here/run.sh" $part "$RECORD_OUT/$part" 2>&1 | sed -u 's/^RESULT /SMOKE seen, not judged: /' | tee "$RECORD_OUT/$part.txt"
        # It ran through: each sentence of the part was observed one way or the other, and the control ran.
        sentences='sentence 1 sentence 3 sentence 5'
        [ $part = form ] || sentences='sentence 4 sentence 5'
        for n in $(grep -o '[0-9]' <<<"$sentences"); do
            grep -qE "SMOKE seen, not judged: sentence $n observed (true|false)" "$RECORD_OUT/$part.txt" ||
                { echo "SMOKE part $part: sentence $n MISSING"; missing=1; }
        done
        [ $part != form ] || grep -q 'SMOKE seen, not judged: control-ok true' "$RECORD_OUT/$part.txt" ||
            { echo "SMOKE part form: the control MISSING"; missing=1; }
        echo "SMOKE part $part ran"
    done
    echo "SMOKE parts form and update: $([ $missing = 0 ] && echo found || echo MISSING)"
    exit $missing
fi
if [ -n "${VNET_SMOKE:-}" ]; then
    bash "$here/run.sh" nowg "$RECORD_OUT/nowg" 2>&1 | sed -u 's/^RESULT /SMOKE seen, not judged: /' | tee "$RECORD_OUT/nowg.txt"
    # It ran through: the cluster formed without `wg`, the tracer saw keys and `wg show` was compared.
    if grep -q 'CHECK nca join on m3: exit 0' "$RECORD_OUT/nowg.txt" && grep -q 'comparisons equal' "$RECORD_OUT/nowg.txt" &&
        grep -q 'CHECK tracer: ' "$RECORD_OUT/nowg.txt"; then
        echo "SMOKE part nowg: found"
        exit 0
    fi
    echo "SMOKE part nowg: MISSING"
    exit 1
fi
for part in form nowg update; do
    bash "$here/run.sh" "$part" "$RECORD_OUT/$part" 2>&1 | tee "$RECORD_OUT/$part.txt"
    echo "part $part ended ${PIPESTATUS[0]}"
    sed -n "s/^RESULT /$part /p" "$RECORD_OUT/$part.txt" >>"$RECORD_OUT/results.txt"
done

# A sentence holds when every part that judges it observed it true.
python3 -I - "$RECORD_OUT/results.txt" <<'PY'
import re, sys
seen = {}
for line in open(sys.argv[1]):
    m = re.match(r"(\w+) (?:sentence (\d) observed (true|false|not-observed)|control-ok (true|false)): (.*)", line.strip())
    if m:
        seen.setdefault(m[2] or "control", []).append((m[1], m[3] or m[4], m[5]))
good = True
needs = {"1": ["form"], "2": ["nowg"], "3": ["form", "nowg"], "4": ["update"], "5": ["form", "nowg", "update"]}
for sentence, parts in needs.items():
    got = {p: v for p, v, _ in seen.get(sentence, [])}
    values = [got.get(p, "not-observed") for p in parts]
    word = "FAIL" if "false" in values else "NOT OBSERVED" if "not-observed" in values else "PASS"
    good &= word == "PASS"
    print(f"RESULT {word} ({sentence}) " + " | ".join(f"{p}: {v}, {d[:260]}" for p, v, d in seen.get(sentence, [])))
control = seen.get("control", [])
ok = bool(control) and control[0][1] == "true"
print(f"RESULT control as expected: {'yes' if ok else 'NO'} {control[0][2] if control else ''}")
sys.exit(0 if good and ok else 1)
PY
