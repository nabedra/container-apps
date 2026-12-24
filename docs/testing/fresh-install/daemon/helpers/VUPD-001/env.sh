set -euo pipefail
umask 077
base=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
[[ "$base" == "$HOME/nca-forward-check" ]] || exit 1
export CARGO_TARGET_DIR="$HOME/.cache/nca120-cargo" CARGO_HOME="$HOME/.cargo" RUSTUP_HOME="$HOME/.rustup"
export HOME="$base/upd-home" PYTHONDONTWRITEBYTECODE=1
export FIX_PREFIX=nca-forward-check-upd FIX_SUBNET=172.31.201
export RECORD_OUT="$HOME/out"
unset NCA_API_KEY NCA_ENDPOINT NCA_BIN_a_faults LIVE_RUN_EXTRA LIVE_DATA_PATH FIX_WORK FIX_UPD
mkdir -p "$HOME/nca127/bin"
cd "$base/upd"
SHARED=docs/testing/1.2.6/daemon/helpers/shared-older
CONTROL=docs/testing/1.2.4/daemon/helpers/VUPD-001/final/control.patch
export NCA_BIN="$HOME/build/a" NCA_BIN_a="$HOME/build/a" NCA_BIN_b="$HOME/build/b" NCA_BIN_control="$HOME/build/control"
