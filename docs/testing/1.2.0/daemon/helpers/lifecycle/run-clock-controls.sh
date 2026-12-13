#!/usr/bin/env bash
set -euo pipefail

root=$(git rev-parse --show-toplevel)
helper="$root/docs/testing/1.2.0/daemon/helpers/lifecycle"
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT

mkdir -p "$fixture/daemon/tests"
cp "$root/README.md" "$fixture/"
cp -r "$root/daemon/src" "$root/daemon/Cargo.toml" "$root/daemon/Cargo.lock" "$fixture/daemon/"
cp -r "$root/daemon/tests/support" "$root/daemon/tests/v3_activation.rs" "$fixture/daemon/tests/"

python3 - "$fixture/daemon/src/state/activation.rs" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
source = path.read_text()
early = "        id: ctx.idx,\n        stopped,\n"
if source.count(early) != 1:
    raise SystemExit("could not identify the deploy-time activation initializer")
source = source.replace(
    early,
    '        id: ctx.idx,\n        started_at: (app == "single-clock").then_some(ctx.at),\n        stopped,\n',
)
deadline_guard = "        || run.expires_at != Some(expires_at)\n"
if source.count(deadline_guard) != 1:
    raise SystemExit("could not identify the stale expiration guard")
path.write_text(source.replace(deadline_guard, ""))
PY

status=0
CARGO_TARGET_DIR="$fixture/target" CARGO_PROFILE_TEST_DEBUG=0 \
    NCA_CLOCK_MANIFEST="$fixture/daemon/Cargo.toml" NCA_CLOCK_SEEDS=1 \
    bash "$helper/run-clock.sh" > "$fixture/controls.log" 2>&1 || status=$?
cat "$fixture/controls.log"
test "$status" -eq 101
grep -q -F 'assertion `left == right` failed: first execution:' "$fixture/controls.log"
grep -q -F 'old deadline stopped extended activation' "$fixture/controls.log"
printf '%s\n' '{"stage":"negative controls passed","deploy_starts_clock":"failed as expected","missing_deadline_guard":"failed as expected"}'
