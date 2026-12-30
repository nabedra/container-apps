#!/usr/bin/env bash
# One part of VROLL-005 on a machine of its own, with the frozen check of ../VROLL-005 as it is.
#
#   part.sh "LETTERS" [control]      from an aws.sh, with $NCA_BIN, $NCA_BIN_control and $RECORD_OUT
#
# The record asks for three machines, two of them ingress, and an app of its own for each case. Each part has that. Two parts
# only mean that fewer cases run beside each other. The deploys, requests and times of each case are those of driver.py.
# Exit 1 when a sentence of these cases is not PASS, or when the control doesn't fail as it has to.
#
# For a try that judges nothing: TRY=1 DEPLOYS=1 STABLE=30 AFTER=10. The control then runs the same cases.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
check=$here/../VROLL-005
letters=${1:?the cases of this part}
export PATH=$PATH:/usr/sbin PYTHONDONTWRITEBYTECODE=1
[ -n "${TRY:-}" ] || unset DEPLOYS STABLE AFTER
unset CASES
mkdir -p "$RECORD_OUT"
bash "$here/buildx.sh"
product=0 control=0

# It judges all cases, so those of the other part are NOT OBSERVED and it never exits with 0 here. part.py says what counts.
CASES=$letters bash "$check/run.sh" "$NCA_BIN" "$RECORD_OUT/product" product || true
# shellcheck disable=SC2086
python3 "$here/part.py" "$RECORD_OUT/product" $letters | tee "$RECORD_OUT/part.txt" || product=1
if [ "${2:-}" = control ]; then
    [ -z "${TRY:-}" ] || export CASES=$letters
    bash "$check/run.sh" "${NCA_BIN_control:?no control build}" "$RECORD_OUT/control" control || control=1
fi
gzip -f "$RECORD_OUT"/*/*.jsonl || true
echo "product: $product, control: ${2:+$control} (0: as it has to be)"
[ "$product" = 0 ] && [ "$control" = 0 ]
