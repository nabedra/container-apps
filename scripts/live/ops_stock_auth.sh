#!/usr/bin/env bash
# Stock Ubuntu and three-node authorization checks. Use only a disposable hosted runner.
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
WORK=$(mktemp -d "${RUNNER_TEMP:?}/stock-auth.XXXXXX")
LOG="$WORK/setup.log"
SOCKET=/run/nca/nca.sock
MODE=${1:?stock or live}
export LIVE_PREFIX=nca-stock-auth LIVE_SUBNET_PREFIX=172.31.246
source "$HERE/lib.sh"

socket_mode() { [[ $("$@" stat -c '%u:%a:%F' "$SOCKET") == '0:600:socket' ]] &&
    [[ $("$@" stat -c '%u:%a' /run/nca) == '0:700' ]]; }

socket_case() {
    local name=$1 user error
    shift
    socket_mode "$@"
    "$@" getent group docker >/dev/null || "$@" groupadd docker
    "$@" useradd --system --no-create-home --groups docker nca-auth-review
    "$@" id -nG nca-auth-review | grep -qw docker
    for user in nobody nca-auth-review; do
        if "$@" runuser -u "$user" -- nca --json status >/dev/null 2>&1; then
            printf 'SEC-035 location=%s user=%s cli_denied=false\n' "$name" "$user"
            return 1
        fi
        error=$("$@" runuser -u "$user" -- curl --max-time 2 -v --unix-socket "$SOCKET" \
            http://localhost/v1/status 2>&1 || true)
        grep -qi 'permission denied' <<<"$error"
    done
    "$@" nca --json apps list >/dev/null
    "$@" systemctl stop nca.service
    "$@" install -d -o root -g root -m 0700 /run/nca
    "$@" install -o nobody -m 0666 /dev/null "$SOCKET"
    test "$("$@" stat -c %u "$SOCKET")" != 0
    "$@" systemctl start nca.service
    wait_until 60 "replacement socket on $name" "$@" test -S "$SOCKET"
    socket_mode "$@"
    wait_until 60 "root app read after restart on $name" "$@" nca --json apps list
    printf 'SEC-035 location=%s root=true nobody_eacces=true docker_group_eacces=true replaced=true\n' "$name"
}

listeners() {
    local name=$1 stage=$2 ingress=$3 tls_route=$4 gateway baseline="$WORK/$1-baseline.ss"
    shift 4
    gateway=$("$@" docker network inspect nca --format '{{(index .IPAM.Config 0).Gateway}}')
    "$@" ss -H -ltnup >"$WORK/$name-$stage.ss"
    python3 "$HERE/ops_stock_auth.py" listeners "$name" "$stage" "$gateway" "$ingress" "$tls_route" \
        "$baseline" "$WORK/$name-$stage.ss"
}

if [[ $MODE == stock ]]; then
    for installed in /etc/nca /usr/local/bin/nca /var/lib/nca; do sudo test ! -e "$installed"; done
    trap 'sudo nca uninstall --purge >/dev/null 2>&1 || true' EXIT
    sudo ss -H -ltnup >"$WORK/ubuntu-baseline.ss"
    sudo install -m 0755 "${NCA_BIN:?}" /usr/local/bin/nca
    sudo nca install >>"$LOG" 2>&1
    wait_until 60 'stock install socket' sudo test -S "$SOCKET"
    addr=$(ip -4 route get 1.1.1.1 | awk '{for (i=1; i<NF; i++) if ($i=="src") print $(i+1)}')
    sudo nca --json init --name stock-auth --advertise "$addr:7400" >/dev/null
    wait_until 60 'stock network' sudo docker network inspect nca
    wait_until 90 'first-machine ingress config applied' sudo sh -ec \
        'ss -H -ltn "sport = :80" | grep -q . && ss -H -ltn "sport = :2019" | grep -q .'
    result=0
    listeners ubuntu after-init 1 0 sudo || result=1
    socket_case ubuntu sudo
    # Verify the detector rejects a socket with an open group/other mode while the parent remains private.
    sudo chmod 0666 "$SOCKET"
    negative=false
    if ! socket_mode sudo; then negative=true; fi
    sudo chmod 0600 "$SOCKET"
    "$negative"
    printf 'SEC-035 control=mode_0666_detected\n'
    wait_until 90 'first-machine ingress restored' sudo sh -ec \
        'ss -H -ltn "sport = :80" | grep -q . && ss -H -ltn "sport = :2019" | grep -q .'
    listeners ubuntu after-restart 1 0 sudo || result=1
    sudo unshare -n python3 "$HERE/ops_stock_auth.py" wildcard-control
    exit "$result"
fi

test "$MODE" = live
trap teardown EXIT
MACHINES=(m1 m2 m3 m4)
LIVE_IMAGES=(busybox:stable nginx:stable-alpine "$CADDY_IMAGE" "$RESOLVER_IMAGE")
build_machine_image
pull_and_save_images
start_machines
prepare_machines
for machine in "${MACHINES[@]}"; do mx "$machine" ss -H -ltnup >"$WORK/$machine-baseline.ss"; done
mx m1 sh -ec 'umask 077; install -d /etc/nca; printf "{\"ingress\":true}\n" >/etc/nca/config.json'
for machine in "${MACHINES[@]}"; do
    mx "$machine" nca install >>"$LOG" 2>&1
    wait_until 60 "socket on $machine" mx "$machine" test -S "$SOCKET"
done
nca_on m1 init --name stock-auth --advertise "$(ip_of m1):7400" >/dev/null
join=$(nca_on m1 token create --scope join-control-plane --ttl 10m --max-uses 2 | python3 "$HERE/lj.py" get token)
for machine in m2 m3; do
    printf '%s' "$join" | nca_on "$machine" join --peer "$(ip_of m1):7400" --token-stdin \
        --advertise "$(ip_of "$machine"):7400" >/dev/null
done
unset join
ready_three() { nca_on m1 machines list | python3 "$HERE/lj.py" machines-ready 3; }
wait_until 180 'three enrolled machines' ready_three
result=0
mx m1 sqlite3 -readonly /var/lib/nca/local.db \
    "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'ca.pem'" >"$WORK/ca.pem"
grep -q 'BEGIN CERTIFICATE' "$WORK/ca.pem"
python3 "$HERE/ops_stock_auth.py" tls "$WORK/ca.pem" before-restart \
    "$(ip_of m1)" "$(ip_of m2)" "$(ip_of m3)" || result=1
for machine in m1 m2 m3; do
    wait_until 60 "network ready on $machine" mx "$machine" docker network inspect nca
    if [[ $machine == m1 ]]; then ingress=1; else ingress=0; fi
    if (( ingress )); then
        wait_until 60 'stock ingress admin endpoint' mx m1 curl --fail --silent --max-time 2 http://127.0.0.1:2019/config/
    fi
    listeners "$machine" no-workloads "$ingress" 0 mx "$machine" || result=1
    socket_case "$machine" mx "$machine"
done
python3 "$HERE/ops_stock_auth.py" tls "$WORK/ca.pem" after-restart \
    "$(ip_of m1)" "$(ip_of m2)" "$(ip_of m3)" || result=1

mx m1 sh -ec 'cat >/tmp/auth-blueprint.json' <<'EOF'
{"apps":[{"name":"web","pods":[{"name":"nginx","image":"nginx:stable-alpine","replicas":2,"ports":[80]}],"routes":[{"name":"web","domain":"auth-review.test","target":"nginx:80","https":"internal"}]},{"name":"batch","pods":[{"name":"idle","image":"busybox:stable","replicas":1,"command":["sh","-c","while :; do sleep 1; done"]}],"jobs":[{"name":"once","image":"busybox:stable","command":["true"]}]}],"connections":[{"source":"batch","target":"web/nginx","ports":[80],"protocol":"tcp"}]}
EOF
nca_on m1 blueprint apply /tmp/auth-blueprint.json >/dev/null
wait_until 150 'two nginx workloads' pod_count_is web nginx 2
wait_until 100 'one busybox workload' pod_count_is batch idle 1
wait_until 60 'internal HTTPS route listener' mx m1 sh -c 'ss -H -lnt "sport = :443" | grep -q .'
mx m1 curl --fail --silent --unix-socket "$SOCKET" -H 'Content-Type: application/json' \
    --data '{"name":"once","image":"busybox:stable","command":["true"]}' \
    http://localhost/v1/apps/batch/jobs >/dev/null

for machine in m1 m2 m3; do
    if [[ $machine == m1 ]]; then ingress=1; else ingress=0; fi
    listeners "$machine" workload "$ingress" "$ingress" mx "$machine" || result=1
    mx "$machine" sh -ec 'test -z "$(docker ps --filter label=nca.alloc --format "{{.Ports}}" | grep -- "->" || true)"'
done

export NCA_STOCK_ADMIN=$(nca_on m1 token create --scope admin | python3 "$HERE/lj.py" get token)
export NCA_STOCK_READ=$(nca_on m1 token create --scope read | python3 "$HERE/lj.py" get token)
join_response=$(nca_on m1 token create --scope join --ttl 15m --max-uses 1)
export NCA_STOCK_JOIN=$(printf '%s' "$join_response" | python3 "$HERE/lj.py" get token)
export NCA_STOCK_JOIN_ID=$(printf '%s' "$join_response" | python3 "$HERE/lj.py" get id)
unset join_response
XDG_CONFIG_HOME="$WORK/cli"
export XDG_CONFIG_HOME
for machine in m1 m2 m3; do
    printf '%s' "$NCA_STOCK_JOIN" | "$NCA_BIN" --json context add "join-$machine" \
        --endpoint "$(ip_of "$machine"):7400" --ca "$WORK/ca.pem" --token-stdin >/dev/null
    if "$NCA_BIN" --json --context "join-$machine" apps list >"$WORK/denied-$machine" 2>&1; then
        printf 'SEC-031 machine=%s CLI did not refuse join bearer\n' "$machine"
        result=1
    elif grep -qi 'forbidden' "$WORK/denied-$machine"; then
        printf 'SEC-031 machine=%s CLI forbidden\n' "$machine"
    else
        printf 'SEC-031 machine=%s CLI wrong denial kind\n' "$machine"
        result=1
    fi
done
python3 "$HERE/ops_stock_auth.py" auth "$WORK/ca.pem" "$(ip_of m4)" \
    "$(ip_of m1)" "$(ip_of m2)" "$(ip_of m3)" || result=1

machine_id=$(printf '%s' "$NCA_STOCK_JOIN" | nca_on m4 join --peer "$(ip_of m1):7400" --token-stdin \
    --advertise "$(ip_of m4):7400" | python3 "$HERE/lj.py" get machine id)
unset NCA_STOCK_JOIN NCA_STOCK_ADMIN NCA_STOCK_READ
wait_until 90 'single retained use enrolls a fourth machine' nca_on m4 apps list
ready_four() { nca_on m1 machines list | python3 "$HERE/lj.py" machines-ready 4; }
wait_until 180 'all four live machine records' ready_four
fourth_joined() { nca_on m1 events list --types machine.joined |
    python3 "$HERE/lj.py" event machine.joined "$machine_id"; }
wait_until 30 'joined event names the fourth machine' fourth_joined
printf 'SEC-031 join_credential_enrolled_after_denials=true joined_event=true\n'
exit "$result"
