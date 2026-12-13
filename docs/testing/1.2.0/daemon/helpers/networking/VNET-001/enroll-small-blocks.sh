#!/usr/bin/env bash
# Enroll a fresh disposable fixture with five usable pod addresses per machine.
set -euo pipefail

here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
# shellcheck source=../../shared/live.sh
source "$here/../../shared/live.sh"

case "$LIVE_PREFIX/$LIVE_SUBNET_PREFIX" in
    nca-v3reuse/172.31.239|nca-v3check/172.31.238) ;;
    *) printf 'Use an owned networking fixture\n' >&2; exit 2 ;;
esac
test ! -e "$KEY_FILE"
test -x "$NCA_BIN"
umask 077
install -m 700 "$NCA_BIN" "$WORK/nca"
sha256sum "$WORK/nca" >"$WORK/candidate.sha256"
for machine in "${MACHINES[@]}"; do
    if ! mx "$machine" test -x /usr/local/bin/nca ||
       [[ $(mx "$machine" sha256sum /usr/local/bin/nca | cut -d' ' -f1) != $(cut -d' ' -f1 "$WORK/candidate.sha256") ]]; then
        docker cp "$WORK/nca" "$(ctr "$machine"):/usr/local/bin/nca"
    fi
    mx "$machine" nca install >>"$LOG"
    wait_until 60 "$machine NCA socket" mx "$machine" test -S /run/nca/nca.sock
done
nca_on m1 init --name "$LIVE_PREFIX" --advertise "$(ip_of m1):7400" \
    --pod-cidr 100.100.40.0/27 --machine-prefix 29 |
    python3 "$HERE/lj.py" get api_key >"$KEY_FILE"
join_machine m2 m1 controller --ingress
join_machine m3 m2 worker
join_machine m4 m2 controller
wait_until 120 "four active machines" active
printf 'Prepared %s with /29 machine blocks\n' "$LIVE_PREFIX"
