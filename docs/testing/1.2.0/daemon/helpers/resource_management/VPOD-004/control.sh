#!/usr/bin/env bash
set -euo pipefail

root=$(git rev-parse --show-toplevel)
helper="$root/docs/testing/1.2.0/daemon/helpers/resource_management/VPOD-004"
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT

mkdir -p "$fixture/daemon/tests"
cp -- "$root/README.md" "$fixture/"
cp -r -- "$root/daemon/src" "$root/daemon/Cargo.toml" "$root/daemon/Cargo.lock" "$fixture/daemon/"
cp -r -- "$root/daemon/tests/support" "$root/daemon/tests/v3_scale_meter.rs" "$fixture/daemon/tests/"

# The fixture uses exactly one cap profile. Change only the two consumers in the
# disposable copy, leaving the declared and allocated reservation untouched.
python3 - "$fixture/daemon/src" <<'PY'
from pathlib import Path
import sys

root = Path(sys.argv[1])
changes = {
    "scaling/mod.rs": [
        ("(u.cpu_milli, a.cpu_milli)", "(u.cpu_milli, 2_000)"),
        ("(u.memory_bytes, a.memory_bytes)", "(u.memory_bytes, 1_024 << 20)"),
    ],
    "machine/usage.rs": [
        ("cpu_milli: a.record.cpu_milli,", "cpu_milli: 2_000,"),
        ("memory_bytes: a.record.memory_bytes,", "memory_bytes: 1_024 << 20,"),
    ],
}
for relative, replacements in changes.items():
    path = root / relative
    content = path.read_text()
    for reserved, cap in replacements:
        if content.count(reserved) != 1:
            raise SystemExit(f"cannot identify one {reserved!r} in {relative}")
        content = content.replace(reserved, cap)
    path.write_text(content)
PY

status=0
CARGO_TARGET_DIR="$fixture/target" CARGO_PROFILE_TEST_DEBUG=0 \
    NCA_VPOD_MANIFEST="$fixture/daemon/Cargo.toml" \
    bash "$helper/run.sh" > "$fixture/run.log" 2>&1 || status=$?
cat "$fixture/run.log"
test "$status" -eq 101
grep -Fq 'cpu-vpod: reservation ratio must reach 2' "$fixture/run.log"
grep -Fq 'reservation and actual amounts for row' "$fixture/run.log"
grep -Fq 'test result: FAILED. 0 passed; 2 failed' "$fixture/run.log"
