#!/usr/bin/env bash
# VUPD-005 on a test machine (scripts/aws/check): the six kills, then (a) on the build that writes in place.
# minutes: 75
# timed: yes
# build: a docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch
# build: b docs/testing/1.2.4/daemon/helpers/shared/final/patches/B.patch
# build: a_faults docs/testing/1.2.4/daemon/helpers/shared/final/patches/A-faults.patch
# build: inplace docs/testing/1.2.4/daemon/helpers/shared/final/patches/A.patch docs/testing/1.2.4/daemon/helpers/VUPD-005/final/inplace.patch
set -euo pipefail
here=docs/testing/1.2.4/daemon/helpers/VUPD-005/final
source "$here/../../shared/final/aws.sh"
source docs/testing/1.2.5/daemon/helpers/VUPD-001/merged.sh
releases
own_key "$NCA_BIN_inplace" ~/nca127/rel/f-u5/A-inplace
trap 'cp -r .run/results .run/chain.log "$RECORD_OUT/" || true' EXIT
bash "$here/drive.sh" a b c d e f control
python3 - <<'PY'
import json, sys
good = True
for name in ("a", "b", "c", "d", "e", "f", "control"):
    r = json.load(open(f".run/results/{name}/result.json"))
    no = [k for k, v in r["sentences"].items() if v is not True]
    ok = not r["missing_records"] and r["kill_on_its_point"] and ("1_one_complete_binary" in no if name == "control" else not no)
    good &= bool(ok)
    print("CHECK", name, "as expected" if ok else "NOT as expected", "| does not hold:", no, "| missing:", r["missing_records"])
sys.exit(not good)
PY
