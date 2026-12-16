#!/usr/bin/env bash
# SEC-043 relay case: adds three controllers (m5, m6, m7) to the fixture cluster of `live enroll`, so that there are
# six controllers: three voters, two standbys (learners) and one controller that is neither.
# Usage: LIVE_PREFIX=nca-bl-sec043 LIVE_SUBNET_PREFIX=172.31.251 LIVE_CLONE=t bash relay-up.sh
#        bash relay-up.sh clean    removes m5, m6, m7 and their volumes
set -u
REPO=$HOME/nca123/${LIVE_CLONE:?}
export LIVE_PREFIX LIVE_SUBNET_PREFIX LIVE_CLONE
export LIVE_WORK=${LIVE_WORK:-$HOME/nca123/live-$LIVE_PREFIX}
# shellcheck disable=SC1091
source "$REPO/docs/testing/1.2.0/daemon/helpers/shared/live.sh"
set +eu +o pipefail
NEW=(m5 m6 m7)
if [ "${1:-}" = clean ]; then
    for m in "${NEW[@]}"; do
        docker rm -f "$(ctr "$m")" >/dev/null 2>&1
        docker volume rm "$(ctr "$m")-docker" >/dev/null 2>&1
    done
    exit 0
fi
is_active() {
    nca_on m1 machines | python3 -c 'import json,sys; want=int(sys.argv[1][1:]); sys.exit(not any(int(x["id"])==want and x["state"]=="active" for x in json.load(sys.stdin)["items"]))' "$1"
}
MACHINES=("${NEW[@]}")
start_machines || { echo "could not start machines"; exit 2; }
for m in "${NEW[@]}"; do
    wait_until 180 "inner Docker on $m" inner_docker_up "$m" || exit 2
    docker cp "$WORK/nca" "$(ctr "$m"):/usr/local/bin/nca"
    mx "$m" nca install >>"$LOG"
    wait_until 60 "NCA socket on $m" mx "$m" test -S /run/nca/nca.sock || exit 2
done
for m in "${NEW[@]}"; do
    join_machine "$m" m1 controller || { echo "join of $m failed"; exit 2; }
    wait_until 180 "$m active" is_active "$m" || exit 2
done
echo "controllers added: ${NEW[*]}"
