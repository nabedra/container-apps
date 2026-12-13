#!/usr/bin/env bash
# Compile two narrowly scoped faults into a disposable candidate copy.
set -euo pipefail

root=$(git rev-parse --show-toplevel)
stage=$1
mkdir -p "$stage/source/daemon"
cp "$root/README.md" "$stage/source/"
cp "$root/daemon/Cargo.toml" "$root/daemon/Cargo.lock" "$stage/source/daemon/"
cp -r "$root/daemon/src" "$stage/source/daemon/"

python3 - "$stage/source/daemon/src" <<'PY'
from pathlib import Path
import sys

source = Path(sys.argv[1])

def alter(name, old, new):
    path = source / name
    contents = path.read_text()
    if contents.count(old) != 1:
        raise SystemExit(f"Expected one mutation site in {path}")
    path.write_text(contents.replace(old, new))

alter("state/activation.rs",
      "WHERE stopped = 0 AND expires_at <= ?1 ORDER BY expires_at, app",
      "WHERE stopped = 0 AND expires_at <= ?1 "
      "AND app NOT LIKE 'vlife003-recovery-control-%' ORDER BY expires_at, app")
alter("machine/reconciler.rs",
      "if a.job.is_some() || a.record.state != AllocationState::Active {\n            continue;\n        }\n        let Some(run)",
      'if a.job.is_some() || a.record.state != AllocationState::Active\n'
      '            || app.starts_with("vlife003-worker-control-")\n'
      '        {\n            continue;\n        }\n        let Some(run)')
alter("machine/view.rs",
      "    a.job.is_none()\n        && app_runtime(view, &a.record.instance.app)",
      '    a.job.is_none()\n        && !a.record.instance.app.starts_with("vlife003-worker-control-")\n'
      '        && app_runtime(view, &a.record.instance.app)')
PY

git rev-parse HEAD
diff -u "$root/daemon/src/state/activation.rs" "$stage/source/daemon/src/state/activation.rs" || test "$?" -eq 1
diff -u "$root/daemon/src/machine/reconciler.rs" "$stage/source/daemon/src/machine/reconciler.rs" || test "$?" -eq 1
diff -u "$root/daemon/src/machine/view.rs" "$stage/source/daemon/src/machine/view.rs" || test "$?" -eq 1

if [[ -n ${VLIFE_BUILD_CACHE:-} && ! -d $stage/target/release ]]; then
    mkdir -p "$stage/target"
    cp -a --reflink=auto "$VLIFE_BUILD_CACHE/release" "$stage/target/"
fi
cargo build --locked --offline --release --jobs 3 --bin nca \
    --manifest-path "$stage/source/daemon/Cargo.toml" --target-dir "$stage/target"
sha256sum "$stage/target/release/nca"
