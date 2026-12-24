#!/usr/bin/env bash
# minutes: 70
# timed: yes
# build: control docs/testing/1.2.5/daemon/helpers/VSET-001/final/control.patch
# judged: no
# A SMOKE run, not a record: nothing here is counted. It shows that the parts of the older records' checks come
# up on 1.2.6. Removed again after the run.

. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
ALL=$RECORD_OUT
echo "=== PERF-001 parts: a host without wg, the ingress state, the ports after uninstall"
sudo DEBIAN_FRONTEND=noninteractive apt-get remove -y -qq --purge wireguard-tools >/dev/null
sudo install -m 755 "$NCA_BIN" /usr/local/bin/nca
sudo nca setup >/dev/null 2>&1 </dev/null; echo "nca setup without wg exit $?"
sleep 15
echo "ingress state $(sudo du -sxB1 /var/lib/private/nca-ingress | cut -f1) bytes"
sudo nca uninstall >/dev/null 2>&1; echo "uninstall exit $?"
sudo systemctl stop 'nca-ingress*' 2>/dev/null
sudo ss -lnt | grep -E ':(80|443) ' || echo "80 and 443 free"
sudo nca uninstall --purge >/dev/null 2>&1; sudo rm -f /usr/local/bin/nca

echo "=== VSET-001 (1) to (4), (3) with nft, and the control"
H=docs/testing/1.2.6/daemon/helpers
sed '/^# .. (5) and (6) on a clean machine/,$d' $H/VSET-001/run.sh >$H/VSET-001/smoke-run.sh
sed 's#"$HELPERS/VSET-001/run.sh"#"$HELPERS/VSET-001/smoke-run.sh"#' $H/VSET-001/aws.sh >"$HOME/vset-smoke.sh"
RECORD_OUT=$ALL/vset bash -c 'mkdir -p "$RECORD_OUT"; bash "$HOME/vset-smoke.sh"'
rm -f $H/VSET-001/smoke-run.sh

echo "=== VZERO-001: cluster, wake, the 50-request step"
mkdir -p "$ALL/vzero"
bash docs/testing/1.2.5/daemon/helpers/VZERO-001/final/runner.sh "$ALL/vzero" --only-ready >"$ALL/vzero/runner.log" 2>&1
echo "runner exit $?"; tail -n 8 "$ALL/vzero/runner.log" | cut -c1-300
python3 -B "$H/shared-older/observations.py" "$ALL/vzero/results.json" VZERO-001

echo "=== VZERO-002: the simulated cluster"
sudo apt-get install -y -qq build-essential curl >/dev/null
command -v cargo >/dev/null || [ -x "$HOME/.cargo/bin/cargo" ] ||
    curl -sSf --max-time 300 https://sh.rustup.rs | sh -s -- -y -q --profile minimal --default-toolchain none
export PATH=$HOME/.cargo/bin:$PATH
(cd "$ROOT/daemon" && timeout 1500 cargo test --locked --features integration-faults --test v3_wake \
    silent_ingress_machine -- --nocapture) >"$ALL/simulated.log" 2>&1
echo "the simulated cluster exited $?"
grep -E "zero pods|test silent|test result" "$ALL/simulated.log" | cut -c1-200
