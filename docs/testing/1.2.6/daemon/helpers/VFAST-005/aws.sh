#!/usr/bin/env bash
# minutes: 55
# The usual 4-CPU machine, as the runner of the 1.2.5 verdict: on 8 CPUs the control answers within the bound.
# build: control 573ac3c5
# VFAST-005: both parts of the 1.2.5 check on the product, then its part 1 on release/1.2.4 at 573ac3c5.
. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
OLD=docs/testing/1.2.5/daemon/helpers/VFAST-005
# The old check builds its control with cargo. The job has built it already: this "cargo" hands it over.
mkdir -p "$HOME/shim"
cat >"$HOME/shim/cargo" <<'SHIM'
#!/bin/sh
mkdir -p "$CARGO_TARGET_DIR/release" && cp "$NCA_BIN_control" "$CARGO_TARGET_DIR/release/nca"
SHIM
chmod +x "$HOME/shim/cargo"
bash "$OLD/run.sh" check "$OUT/check"
echo "the check on the product exited $?"
PATH=$HOME/shim:$PATH bash "$OLD/run.sh" control "$OUT/control"
echo "the check on the control exited $?"
python3 -B "$HELPERS/VFAST-005/judge.py" "$OUT"
