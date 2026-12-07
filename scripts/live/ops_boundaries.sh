#!/usr/bin/env bash
# Focused lifecycle and security observations against a disposable three-machine fleet.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK="$(cd "$HERE/../.." && pwd)/target/live"
LOG="$WORK/live.log"
LIVE_PREFIX=nca-review-boundaries
LIVE_SUBNET_PREFIX=172.31.245
export LIVE_PREFIX LIVE_SUBNET_PREFIX
source "$HERE/lib.sh"
trap teardown EXIT

LIVE_KEEP=1 bash "$HERE/run.sh"

socket_contract() {
    local machine=$1 state
    state=$(mx "$machine" stat -c '%u:%a:%F' /run/nca/nca.sock)
    test "$state" = '0:600:socket'
    test "$(mx "$machine" stat -c '%u:%a' /run/nca)" = '0:700'
    printf 'SEC-035 machine=%s socket=%s run_dir=0:700\n' "$machine" "$state"
}

for machine in "${MACHINES[@]}"; do
    socket_contract "$machine"
    mx "$machine" getent group docker >/dev/null || mx "$machine" groupadd docker
    mx "$machine" useradd --system --no-create-home --groups docker nca-socket-check
    for user in nobody nca-socket-check; do
        if mx "$machine" runuser -u "$user" -- nca --json status >/dev/null 2>&1; then
            printf 'SEC-035 machine=%s user=%s unexpected_cli_success\n' "$machine" "$user"
            exit 1
        fi
        error=$(mx "$machine" runuser -u "$user" -- curl --max-time 2 -v --unix-socket /run/nca/nca.sock \
            http://localhost/v1/status 2>&1 || true)
        grep -qi 'permission denied' <<<"$error"
        printf 'SEC-035 machine=%s user=%s cli_denied=true connect_eacces=true\n' "$machine" "$user"
    done
    nca_on "$machine" apps list >/dev/null
    mx "$machine" systemctl stop nca.service
    mx "$machine" install -d -o root -g root -m 0700 /run/nca
    mx "$machine" install -o nobody -m 0666 /dev/null /run/nca/nca.sock
    test "$(mx "$machine" stat -c %u /run/nca/nca.sock)" != 0
    mx "$machine" systemctl start nca.service
    wait_until 30 "socket replaced on $machine" mx "$machine" test -S /run/nca/nca.sock
    socket_contract "$machine"
    printf 'SEC-001 machine=%s listener_inventory follows\n' "$machine"
    mx "$machine" ss -ltnup
done

export NCA_BOUNDARY_ADMIN=$(nca_on m1 token create --scope admin | python3 "$HERE/lj.py" get token)
export NCA_BOUNDARY_READ=$(nca_on m1 token create --scope read | python3 "$HERE/lj.py" get token)
export NCA_BOUNDARY_JOIN=$(nca_on m1 token create --scope join --ttl 10m --max-uses 1 | python3 "$HERE/lj.py" get token)
mx m1 sqlite3 -readonly /var/lib/nca/local.db \
    "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'ca.pem'" >"$WORK/boundary-ca.pem"
http_status=0
python3 "$HERE/ops_http.py" "$WORK/boundary-ca.pem" "$(ip_of m1)" "$(ip_of m2)" "$(ip_of m3)" || http_status=$?

snapshot() {
    local machine=$1
    mx "$machine" docker ps --filter label=nca.alloc --format '{{.ID}}' |
        mx "$machine" xargs -r docker inspect --format '{{.Id}} {{.State.StartedAt}} {{index .Config.Labels "nca.alloc"}}' |
        sort
}

before=$(snapshot m1)
if [[ -z "$before" ]]; then
    printf 'REC-001 snapshot has no containers on the exercised machine\n'
    exit 1
fi
mx m1 mkdir -p /etc/systemd/system/nca.service.d
printf '[Service]\nRestart=no\n' | mx m1 tee /etc/systemd/system/nca.service.d/review.conf >/dev/null
mx m1 systemctl daemon-reload
mx m1 systemctl kill --signal=KILL nca.service
wait_until 15 'm1 daemon exited after SIGKILL' mx m1 sh -c 'test "$(systemctl show -p MainPID --value nca.service)" = 0'
test "$(snapshot m1)" = "$before"
mx m1 systemctl start nca.service
wait_until 30 'm1 local API serves after SIGKILL' nca_on m1 apps list
test "$(snapshot m1)" = "$before"
printf 'FT-001 REC-001 m1_quick_sigkill_restart=true unchanged_container_ids_and_start_times=%s\n' "$(wc -l <<<"$before")"
mx m1 rm -f /etc/systemd/system/nca.service.d/review.conf
mx m1 systemctl daemon-reload
exit "$http_status"
