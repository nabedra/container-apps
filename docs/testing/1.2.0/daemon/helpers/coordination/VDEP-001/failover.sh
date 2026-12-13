#!/usr/bin/env bash
# Read membership and verify v3 CLI writes through a surviving fixed controller.
set -euo pipefail

TEST_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
source "$TEST_DIR/../../shared/live.sh"
APP=bootstrap-$(date +%s)

cluster_identity() {
    python3 -c 'import json,sys; s=json.load(sys.stdin); print(s["id"],s["voter_ids"],s["machine_count"])'
}

for machine in m1 m2 m4; do
    before=$(nca_on "$machine" cluster status)
    printf '%s before %s\n' "$machine" "$(printf '%s' "$before" | cluster_identity)"
    for path in /v2/deploy /v3/deploy; do
        output=$(mx "$machine" curl -sS -w '\n%{http_code}' --unix-socket /run/nca/nca.sock \
            -X POST -H 'X-NCA-API-Version: 2' -d '{}' "http://localhost$path")
        printf '%s\n' "$output" | tail -n 1 | grep -qx 410
        printf '%s\n' "$output" | head -n -1 |
            python3 -c 'import json,sys; assert json.load(sys.stdin)["error"]["code"] == "incompatible_api"'
        printf '%s controller socket %s: 410 incompatible_api\n' "$machine" "$path"
    done
    after=$(nca_on "$machine" cluster status)
    [ "$before" = "$after" ]
done

client m1 python3 - <"$TEST_DIR/versions.py"
before=$(nca_on m1 cluster status)
identity=$(printf '%s' "$before" | cluster_identity)
old_leader=$(printf '%s' "$before" | python3 "$HERE/lj.py" get leader_id)
case $old_leader in
    0000000000000001) leader=m1; survivor=m2 ;;
    0000000000000002) leader=m2; survivor=m1 ;;
    0000000000000004) leader=m4; survivor=m1 ;;
    *) exit 1 ;;
esac
trap 'mx "$leader" systemctl start nca' EXIT
mx "$leader" systemctl stop nca

new_leader() {
    local status
    status=$(nca_on "$survivor" cluster status) || return 1
    printf '%s' "$status" |
        python3 -c 'import json,sys; s=json.load(sys.stdin); assert s["quorum_available"] and s["leader_id"] and s["leader_id"] != sys.argv[1]' "$old_leader"
}
wait_until 30 "new leader visible through $survivor" new_leader
printf '{"resources":[{"kind":"app","spec":{"id":"%s","image":"%s/live/busybox:stable","scale":0}}]}\n' "$APP" "$REGISTRY" |
    mx "$survivor" sh -ec 'cat > /tmp/bootstrap-v3.json'
nca_on "$survivor" deploy -f /tmp/bootstrap-v3.json
nca_on "$survivor" app get "$APP"
t0=$(now_ms)
mx "$leader" systemctl start nca
trap - EXIT
wait_until 60 "restarted controller sees the committed app" nca_on "$leader" app get "$APP"
for machine in m1 m2 m4; do
    after=$(nca_on "$machine" cluster status)
    [ "$identity" = "$(printf '%s' "$after" | cluster_identity)" ]
done
printf 'Former leader %s observed the survivor write in %sms after restart\n' "$leader" "$(($(now_ms) - t0))"
nca_on "$survivor" app remove "$APP"
