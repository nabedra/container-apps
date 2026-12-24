#!/usr/bin/env bash
# minutes: 40
# PERF-001: the 1.2.5 script, run on this machine's own host, with what 1.2.6 needs: the ingress has state
# of its own and a copy of the binary that it runs (both counted in the disk NCA adds), and it holds 80 and 443 after `nca uninstall` (stopped before k3s).
. docs/testing/1.2.6/daemon/helpers/shared-older/env.sh
OLD=$ROOT/docs/testing/1.2.5/daemon/helpers/PERF-001/final
# A stock server image has no wireguard-tools; scripts/aws/box.sh installs it on every test machine.
sudo DEBIAN_FRONTEND=noninteractive apt-get remove -y -qq --purge wireguard-tools >/dev/null
command -v wg && echo "wg is still on the host"
NEW=$OLD/run-on-aws.sh
sed -e 's|^NCA_DISK=\$((D_BIN + D_ETC + D_VAR + STORE))$|D_ING=$(du_b /var/lib/private/nca-ingress); echo "ingress state $D_ING"; NCA_DISK=$((D_BIN + D_ETC + D_VAR + STORE + D_ING))|' \
    -e 's|^D_BIN=\$(du_b /usr/local/bin/nca)$|D_BIN=$(du_b "/usr/local/bin/nca /usr/local/libexec/nca")|' \
    -e 's|^step "k3s server"$|sh_on "systemctl stop \x27nca-ingress*\x27 2>/dev/null; true"\nstep "k3s server"|' \
    "$OLD/run.sh" >"$NEW"
[ "$(grep -c 'nca-ingress' "$NEW")" = 2 ] && grep -q '^D_BIN=.*/usr/local/libexec/nca' "$NEW" || { echo "NOT OBSERVED the script: the changes did not apply"; exit 1; }
timeout 1800 bash "$NEW" "$OUT/check"
echo "the check exited $?"
rm -f "$NEW"
python3 -B "$HELPERS/PERF-001/judge.py" "$OUT/check"
