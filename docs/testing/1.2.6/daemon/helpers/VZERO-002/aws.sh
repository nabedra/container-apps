#!/usr/bin/env bash
# minutes: 60
# timed: yes
# VZERO-002: the live steps of the 1.2.5 copy of vzero.py (they follow VZERO-001's on one cluster), then the
# simulated cluster of the last sentence, the product's test silent_ingress_machine.
. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
bash docs/testing/1.2.5/daemon/helpers/VZERO-001/final/runner.sh "$OUT/check"
echo "the check exited $?"
sudo apt-get install -y -qq build-essential curl >/dev/null
command -v cargo >/dev/null || [ -x "$HOME/.cargo/bin/cargo" ] ||
    curl -sSf --max-time 300 https://sh.rustup.rs | sh -s -- -y -q --profile minimal --default-toolchain none
export PATH=$HOME/.cargo/bin:$PATH
(cd "$ROOT/daemon" && timeout 1500 cargo test --locked --features integration-faults --test v3_wake \
    silent_ingress_machine -- --nocapture) >"$OUT/simulated.log" 2>&1
echo "the simulated cluster exited $?"
tail -n 15 "$OUT/simulated.log"
python3 -B "$HELPERS/shared-older/observations.py" "$OUT/check/results.json" VZERO-002 "$OUT/simulated.log"
