#!/bin/bash
# bash first.sh KEY_FILE. Create the cluster on one of the three controllers, and print which.
# The published 1.2.12 asks its source once a day, at a time that follows from the random ID of
# the cluster. So set up and purge until that time is 5 to 17 minutes away.
set -euo pipefail
key=$1
search() {
    # Three searches find one in about 3 minutes.
    local m=$1 c=$FIX_PREFIX-m$1 left n=0
    while [[ ! -e $FIX_WORK/first ]]; do
        ((SECONDS < 1200))
        n=$((n + 1))
        timeout 120 docker exec "$c" nca --json setup --name "$FIX_PREFIX" \
            --advertise "$FIX_SUBNET.$((10 + m)):7400" >"$FIX_WORK/setup-$m" 2>>"$FIX_WORK/first.log" </dev/null
        left=$(docker exec "$c" nca --json update status | jq '.next_check / 1000 - now | floor')
        if [[ $MODE == second ]]; then left=300; fi # 1.3.0 checks every minute here
        if ((left >= 300 && left <= 1020)) && mkdir "$FIX_WORK/first.lock" 2>/dev/null; then
            jq -r .api_key "$FIX_WORK/setup-$m" >"$key"
            rm "$FIX_WORK/setup-$m"
            echo "m$m after $n clusters, daily check in $left s" >>"$FIX_WORK/first.log"
            echo "m$m" >"$FIX_WORK/first.new"
            mv "$FIX_WORK/first.new" "$FIX_WORK/first"
            return
        fi
        # It cannot remove /var/lib/nca itself, a mount point here. Everything in it has to go.
        docker exec "$c" nca --json uninstall --purge >>"$FIX_WORK/first.log" 2>&1 || true
        # The CLI also keeps the address and the CA of the cluster that is gone in root's home.
        [[ -z $(docker exec "$c" sh -c 'rm -r /root/.config/nca; ls -A /var/lib/nca; ls -d /etc/nca 2>/dev/null') ]]
        rm "$FIX_WORK/setup-$m"
    done
}
pids=()
for m in 1 2 3; do
    search "$m" &
    pids+=($!)
done
for pid in "${pids[@]}"; do wait "$pid"; done
cat "$FIX_WORK/first"
